# Design: async route/record API and Postgres store

- Status: Proposed (revision 3: revision 2 plus the fixes from its re-review)
- Author: Bhasker Raju
- Date: 2026-12-04
- Decision record: [ADR 0005](../../decisions/0005-async-route-record-postgres.md)
- Builds on: [ADR 0001](../../decisions/0001-message-tree-and-placement.md),
  [ADR 0002](../../decisions/0002-routing-algorithm.md),
  [ADR 0004](../../decisions/0004-llm-review-of-tentative-decisions.md)
- Inputs: a brainstorm brief and a review of revision 1. Both were removed
  once this design and ADR 0005 recorded what was accepted from them; they
  remain in git history (commits `fd12819` and `f711db7`).

Revision 2 applies the author's decisions after review:

- **Async only.** The sync API and the sync SQLite store are removed. This is a
  breaking release.
- **No tree cache.** Every call loads the conversation from the store.
- **CPU work runs in the executor.** Parsing the loaded tree, routing and
  re-applying run off the event loop.
- **Public-only rename.** Only `tree_id` and the decision's topic fields are
  renamed.
- **Async viewer.** It makes no blocking calls.

This file is the design. ADR 0005 is the short decision record.

## Overview

branchy (`branchy-chat`, version 0.4.0) stores a chat as a tree of messages.
Before each reply it decides which branch a new user message belongs to, and it
sends the model only that branch's history. Today one synchronous call,
`BranchingChat.add_message`, does three jobs: it routes the message, writes a
reply with branchy's own LiteLLM model, and saves both to SQLite.

This design makes branchy usable from any agent SDK (LangGraph, the OpenAI
Agents SDK, the Anthropic SDK, a hand-written loop) without importing any of
them. It also makes branchy usable from async web servers and from several
server instances at once. It covers two releases:

- **0.5.0:** an async-only API.
  - `route()` returns the routed history.
  - The caller runs its own model and tools, then calls `record()` with the
    final answer.
  - SQLite is accessed through `aiosqlite`, and the viewer is async.
- **0.6.0:** an optional async Postgres store, so several server instances
  share one conversation store. SQLite stays the default.

Routing rules do not change. The LiteLLM check still runs only on TENTATIVE
placements ([ADR 0004](../../decisions/0004-llm-review-of-tentative-decisions.md)).

## Glossary

- **Thread:** one whole conversation or session, named by `thread_id`. In 0.4.0
  this was called `tree_id`.
- **Topic:** one branch of related messages inside a thread, named by
  `topic_id` (the id of its first user message). In 0.4.0 routing output called
  this a "thread".
- **Action:** what the router does with a new message:
  - `CONTINUE`: the message follows the latest reply of the current topic.
  - `SWITCH`: it goes back to the latest reply of another topic.
  - `FORK`: it attaches to an earlier reply that already has a later message.
  - `NEW`: it starts a new topic.
- **FIRM / TENTATIVE:** the rules' confidence. TENTATIVE placements (uncertain
  score band, unclear reference, or a narrow margin) get the LiteLLM check;
  FIRM ones never do.
- **Sticker:** a short keyword summary of a topic. It is derived from the
  messages and stored only for the viewer.
- **Topic return / history lost:** these are evaluation measures.
  - A *topic return* is a message that goes back to an earlier topic.
  - *History lost* counts placements whose routed history misses messages the
    correct branch had.

## The Problem

1. **An SDK cannot get the routed history before it has a reply.** branchy has
   no public call that works in the order an SDK needs.
   - `add_message(prompt)` writes the reply itself, which bypasses the SDK's
     model and tools.
   - `add_message(prompt, assistant_message=answer)` routes only at save time.
     That is after the SDK has already sent some history to its model.
   - Placing the message with `reply_to=` records `decided_by="explicit"`.
     The viewer and `explain()` then show no scores or LLM review for that turn.
   - Getting the history first needs the private methods `_sync()` and
     `_route()`.
2. **Agent SDKs retry, and branchy would store a turn twice.** branchy has no
   way to recognise a turn it has already stored.
3. **The gap between routing and saving becomes long.** With an SDK in the
   middle, the gap is the whole agent run: seconds to minutes. Another process
   can write to the same conversation in that time. Today's conflict handling
   routes the message again, so the stored decision would not match the history
   the model saw.
4. **A web server process blocks while branchy works.** SQLite access and the
   LiteLLM check are synchronous. In an async server such as FastAPI, one
   blocking call holds up every request in that process. The LiteLLM check
   typically takes about 1 s and can take up to its 10 s timeout.
5. **Several server instances cannot share a SQLite file.** Under autoscaling
   each instance has its own disk, so one conversation would be split across
   several files. Putting SQLite on a network filesystem is not a fix, because
   its locking is unreliable there.

## Goals

- **G1. Route before the reply.** A caller can get the routed history without
  branchy writing a reply, and without private methods.
- **G2. Full routing record for SDK turns.** A turn saved through `record()`
  keeps its scores, checks and LLM review. `decided_by` is `"rules"` or
  `"llm"`, and is `"explicit"` only when the caller placed the message
  explicitly.
- **G3. Retries after a successful `record()` are harmless.**
  - Once `record()` has succeeded, calling `route()` or `record()` again with
    the same `message_id` returns the stored turn. It writes nothing and routes
    nothing.
  - A retry before `record()` has succeeded routes again. That second routing
    can differ if the LLM check runs again.
- **G4. The stored decision matches what the model saw.** A conflict at save
  time never changes the parent the history was built from. The stored action
  is correct for the tree as saved.
- **G5. No conversation state between calls.** branchy keeps no conversation
  tree in memory between calls. A failed or cancelled `record()` leaves only
  what the store committed. The only memory that lasts across calls is the
  router's bounded per-message memo (§5). It holds terms and embeddings
  derived from message text, and losing it never changes a result.
- **G6. Nothing blocks the event loop.**
  - Store I/O and the LiteLLM call are awaited.
  - Tree parsing, routing and re-applying run in the event loop's default
    executor.
  - Under the GIL, those executor threads still share the CPU with the loop.
    The loop is therefore slowed by that work, not stopped by it.
- **G7. A shared store for several instances.** With `PostgresStore`, processes
  on several machines that share one Postgres database each see every turn the
  others saved. The limit is the database's connection capacity.
- **G8. SQLite stays the default.** `pip install branchy-chat` needs no
  database server.
- **G9. Routing accuracy does not drop.** Rules-only results on the bundled
  eval sets are identical before and after the refactor.

## Non-Goals

- **No sync API.** `BranchingChat` is async-only. This is the breaking change
  in 0.5.0. A sync program wraps its whole session in one
  `asyncio.run(main())`. It must not call `asyncio.run` once per message,
  because the store connection, the Postgres pool and the viewer task all
  belong to one event loop (§1).
- **No SDK-specific code.** There is no LangGraph or OpenAI module, middleware
  or extra. README examples show SDK use instead.
- **No storage of tool calls, intermediate messages or system prompts.** Only
  the user prompt, the final answer and the routing decision are stored.
- **No access to an SDK's state or checkpointer.**
- **No change to routing.** No new rules or thresholds, and no switch for the
  LLM check.
- **No caller-supplied model for the routing check.** It keeps using LiteLLM.
- **No ordering of overlapping turns.** Two prompts in flight on one thread are
  each routed without the other. The later save is marked `stale`.
- **No tree cache in these releases.** One may be added later if measurements
  call for it.
- **No delete API, no non-text content, no viewer authentication.**

## Critical User Journeys (CUJs)

### CUJ 1: OpenAI SDK script uses branchy for history

- **Given** an async script that uses the OpenAI SDK, and one `BranchingChat`
  with the default SQLite store.
- **When** for each user message it awaits `route(prompt, thread_id=...)`,
  sends `turn.messages` to its OpenAI client, and awaits
  `record(turn, answer)`.
- **Then** the client received only the routed branch plus the prompt. The
  stored turn has `decided_by` set to `"rules"` or `"llm"`, with full scores.
  branchy called LiteLLM only if the placement was TENTATIVE.

### CUJ 2: An agent SDK retries a step after record succeeded

- **Given** an SDK that passes its own id as `message_id`.
- **When** `record()` succeeded but the SDK did not see the result, so it runs
  the step again with the same id.
- **Then:**
  - The second `route()` returns the stored turn, with `replayed=True`.
  - The second `record()` returns the stored turn and its stored answer, and
    writes nothing.
  - The thread contains the turn once.

### CUJ 3: A conflicting write during a long agent run

- **Given** two processes share one store. Process A has routed, and its agent
  run takes 40 s.
- **When** process B saves a turn under the same parent, and then A records.
- **Then** A's turn is saved under the parent its history came from.
  - Its action is recomputed for the tree as saved. A `CONTINUE` becomes `FORK`
    when B's turn already follows that reply.
  - The original action is kept in `reclassified_from`, and `stale=True`.
  - Nothing is routed again.

### CUJ 4: An async FastAPI endpoint

- **Given** a FastAPI app that creates one `BranchingChat` in its lifespan
  handler.
- **When** many requests arrive at once, and some of them trigger the LLM
  check.
- **Then** other requests keep being served while one waits on the store or
  the check.

### CUJ 5: An autoscaled deployment on Postgres

- **Given** three FastAPI instances that use the same `PostgresStore`
  connection string.
- **When** one user's consecutive messages go to different instances.
- **Then** every instance routes against the full conversation, and no turn is
  lost or duplicated.

### CUJ 6: Upgrading from 0.4.0

- **Given** an app on 0.4.0 with an existing `.branchy/branchy.sqlite3`.
- **When** it upgrades to 0.5.0.
- **Then:**
  - Its code must change: calls are awaited, and `tree_id=` becomes
    `thread_id=`.
  - Its database file opens unchanged.
  - Old routing records load.
  - The CHANGELOG lists every change.

## Technical Plan

### 1. Public API (0.5.0)

```text
BranchingChat(*, model, api_key=None, api_base=None, router_config=None,
              system_prompt=None, store="default", thread_id="default",
              memo_size=10_000, viewer=False, viewer_policy="auto",
              viewer_threads=None, viewer_host=..., viewer_port=...,
              viewer_refresh_seconds=...)

  async route(prompt, *, thread_id=None, message_id=None,
              reply_to=None, new_topic=False) -> Turn
  async record(turn, final_answer) -> Turn
  async add_message(prompt, assistant_message=None, *, thread_id=None,
                    message_id=None, reply_to=None, new_topic=False) -> Turn
  async show_tree(thread_id=None) -> str
  async show_subtree(message_id, thread_id=None) -> str
  async explain(turn) -> str
  async describe(turn) -> str
  async message_id(label, thread_id=None) -> str | None
  async export_viewer_html(path, thread_id=None) -> None
  async start_viewer() / async stop_viewer();  viewer_url -> str | None
  viewer_app(threads=None) -> ASGI app
  async aclose();  async with BranchingChat(...) as chat: ...
```

- **One object for the whole application.** It holds one router, one LiteLLM
  client and one store. `thread_id` is passed per call. The constructor's
  `thread_id` is only the default for calls that omit it.
- **State.** The object keeps no per-conversation state between calls. There
  is no `tree` attribute, and there are no `last_decision`, `last_message_id`
  or `last_reply`. Results are returned as a `Turn`.
- **Store argument.** `store` accepts any of the following:
  - a `TreeStore`;
  - the string `"default"`, meaning `.branchy/branchy.sqlite3`;
  - `None`, meaning an in-memory `MemoryStore`;
  - a path;
  - a URL from 0.6.0 on. A string that contains `://` goes through
    `open_store()` (§10), so it is never mistaken for a file path.

  `aclose()` closes the store only if branchy created it. A store object that
  the caller passed in is left open.
- **One event loop.** The object records the event loop of its first awaited
  call. A later call from a different loop raises `RuntimeError`, with a
  message that says to keep one `asyncio.run(main())` for the whole program.
- **Ids.** `thread_id` and `message_id` must match `^[A-Za-z0-9._:-]{1,128}$`.
  Otherwise `route()` and `add_message()` raise `ValueError`. Callers' SDK ids
  (uuids, `run-123:step-4`) fit. The viewer also HTML-escapes every id it
  prints (§12).
- **Changed or removed, compared with 0.4.0.** The CHANGELOG lists each item:
  - All methods are coroutines.
  - The constructor argument `tree_id=` is now `thread_id=`.
  - `add_message`:
    - returns a `Turn`, where it used to return the message id string;
    - its first parameter is now called `prompt`, where it used to be
      `user_message`.
  - `describe` and `explain` take a `Turn`, where they used to take an
    optional decision.
  - Removed attributes and methods:
    - `tree`, `last_decision`, `last_message_id` and `last_reply`;
    - `close()`, sync `__enter__`/`__exit__` and `viewer_app(kind=)`.

    The replacements are `aclose()`, `async with` and `viewer_app()`, which is
    ASGI only.
  - The `SQLiteStore` on `sqlite3` is removed, and `branchy.store` moves to
    `branchy.stores`.
  - The store method `list_trees` is now `list_threads`, and `close` is now
    `aclose`.
  - `LiteLLMClient.complete`/`reply` are now `acomplete`/`areply`.
  - `RoutingJudge.review` and its completion-function argument are removed.
  - `viewer.wsgi_app` and the threaded `TreeViewer` are removed.
- **`ThreadRouter` keeps its name.** Under the public-only rename, internal
  names (`ThreadRouter`, `ThreadScore`, `RouterState` fields) are not renamed
  in these releases.

### 2. The `Turn` value

`Turn` is a pydantic model in `branchy/turn.py`. It holds no reference to the
chat object, store or tree, so it can be serialised and recorded by another
process. It is trusted server-side state: do not send it through clients.

| Field | Meaning |
|---|---|
| `thread_id` | the conversation |
| `message_id` | the user message id, caller-supplied or generated (uuid4) |
| `prompt` | the user message text |
| `decision` | the `RoutingDecision`, after the LLM check if it ran |
| `base_version` | the thread's stored version when it was routed |
| `history` | the routed branch as `[{"role", "content"}]`, oldest first, without the prompt |
| `messages` | `history` plus the prompt as a user message |
| `replayed` | `True` when `route()` found the turn already stored |
| `answer` | `None` until recorded; then the stored answer |

`history` and `messages` contain no system message, and never contain tool
calls.

When `route()` returns a replayed turn, `history` is the stored parent's path,
`decision` is the stored routing record, and `base_version` is the stored
`decision.base_version`. When no `message_id` is given, `route()` generates a
uuid4 before calling `core.plan_route`.

### 3. `RoutingDecision` changes

- `thread_id` is renamed `topic_id`, and `threads` is renamed `topics`.
  - Reading stored data accepts both names, through pydantic `AliasChoices`.
    This keeps 0.4.0 records loadable.
  - Output uses only the new names.
  - No deprecated properties are kept.
- New optional fields:
  - `base_version: Optional[int] = None` and
    `saved_version: Optional[int] = None`: the thread's version when the turn
    was routed and when it was saved.
    - The version is the per-thread counter that each successful save raises
      by 1.
    - `plan_record` sets `saved_version = expected_version + 1` before the
      save, because the value is stored in the node's routing JSON.
  - `stale: bool = False`: `True` when another turn was saved between routing
    and saving.
  - `reclassified_from: Optional[Action] = None`: the action at routing time.
    It is set only when re-applying changed the action.

### 4. Concurrency model

**The store's version check is the only concurrency control.** branchy holds
no locks across calls and keeps no conversation in memory.

- Every `save_turn` names the version it was computed from. The store rejects
  the save with `StoreConflict` if the version has moved.
- Each call loads the thread, works on that private copy, and discards it.
- A failure or cancellation can leave only two outcomes: the store committed
  the turn, or it did not. Calling `record()` again with the same `Turn` is
  safe in both cases.

### 5. Where work runs

| Work | Runs |
|---|---|
| Store reads and writes | awaited on the store |
| LiteLLM check and reply | awaited through `litellm.acompletion` |
| Every function in `branchy/core.py` (tree parsing, replay, routing, building the turn, re-applying, preparing a save) | `loop.run_in_executor(None, ...)` |
| Viewer page rendering and file writes | `loop.run_in_executor(None, ...)` |

One rule covers all of this: every call into `core.py` goes through the
executor. `core.py` is plain synchronous Python. It does no I/O, uses no
threads, and does not import `asyncio`.

**The router memo.** There is one router per `BranchingChat`, and it serves
every thread. It memoises per-message features: the terms and both embeddings
that `_node_features` computes today in `router.py:199-220`.

- Without a tree cache, this memo is what keeps routing cost close to 0.4.0.
- 0.5.0 makes three changes:
  - `_features` becomes a bounded LRU of `memo_size` entries (default 10,000
    messages), guarded by a `threading.Lock` because executor threads share
    it;
  - the unused `_bg_cache` is removed;
  - sticker refresh reads message terms from a bounded term memo with the
    same key, instead of the per-tree `_terms_cache` (`tree.py:20`).
- Both memos are keyed by `(thread_id, message_id)`, because caller message
  ids are unique only within a thread (§1).
- Message content never changes, so an evicted entry is recomputed and gives
  the same result.

### 6. `core.py` interface

This is the only description of these functions. The implementation steps
refer to it.

```text
plan_route(snapshot, thread_id, prompt, *, message_id, reply_to, new_topic,
           router, judge) -> RoutePlan
    Builds the tree from the snapshot (empty if None).
    Replay: an existing user node with message_id and the same prompt
      (exact string match) -> RoutePlan(turn=<stored Turn, replayed=True>).
      The same id with a different prompt, or an id of an assistant node
      -> ValueError.
    Otherwise runs the rules (explicit placement with reply_to/new_topic
      sets decided_by="explicit" and needs no check), then
      judge.prepare(...) -> RoutePlan(tree, thread_id, message_id, prompt,
      decision, review_request or None, base_version).

finish_route(plan, *, answer=None, error=None, latency_ms=None,
             judge, router) -> Turn
    Uses plan.tree (the snapshot is parsed once per route() call).
    Applies judge.conclude(...) when a review ran, then builds the Turn
    (history from the decision's target).

plan_record(snapshot, turn, final_answer, *, router) -> RecordPlan
    Builds the tree from the snapshot.
    Duplicate: the tree holds turn.message_id as a user node with the same
      prompt -> RecordPlan(duplicate=<stored Turn with stored answer>).
      Different prompt -> ValueError.
    Validation: the target is None or an assistant node in this thread;
      otherwise ValueError.
    Re-apply when the snapshot version != turn.base_version: keep the
      target, recompute action and topic_id with the router's _classify,
      set stale=True and reclassified_from if the action changed.
      An explicit placement keeps decided_by="explicit".
    Sets base_version, saved_version (= expected_version + 1) and stale on
      the decision, applies the turn to the private tree (user node id =
      turn.message_id), calls tree.refresh_stickers() as chat.py:312 does
      today, and returns RecordPlan(expected_version, tree_meta, nodes,
      stickers, decision).

RoutePlan and RecordPlan are dataclasses. RoutePlan.turn is set only for a
replay; RecordPlan.duplicate is set only for a duplicate. RecordPlan.turn is
the Turn as it will be stored (decision as saved, answer set), which
record() returns after the save.
```

Details settled in Step 5:

- `plan_route` and `plan_record` check both ids against the §1 pattern, and
  raise `ValueError` when the snapshot belongs to another thread.
- `judge` may be `None`: then no LLM check is prepared.
- A replayed 0.4.0 node that has no routing record gets a FIRM `explicit`
  decision (`NEW`, or `SWITCH` to its stored parent), so replay never fails
  on old data.
- When re-applying changes the action, the reason gains
  `| stale: re-applied on version <n>: <old> -> <new>`.
- `ConversationTree.from_dict` reads `thread_id`, falling back to `tree_id`.

### 7. `route()` and `record()` flow

`route()`:

1. `snapshot = await store.load(thread_id)`.
2. `plan = await executor(core.plan_route, ...)`. If it is a replay, return the
   stored turn.
3. If `plan.review_request` is set, its `error` is empty and `route()` awaits
   `llm.acomplete(request.messages)` inside
   `asyncio.wait_for(..., JUDGE_TIMEOUT_S)`.
   - A timeout or error is passed on as `error=`.
   - Only the network call is inside the timeout.
   - `latency_ms` is measured around the network call only, so executor
     queue time is not counted.

   If the request already has an `error` (set by `prepare`), the call is
   skipped and that error is passed on.
4. `turn = await executor(core.finish_route, ...)`. Nothing is written.

`record()`, for up to 5 attempts:

1. `snapshot = await store.load(turn.thread_id)`.
2. `plan = await executor(core.plan_record, ...)`. If the turn is a duplicate,
   log `record.duplicate` with `answer_matches`, then return the stored turn.
   The first recorded answer wins.
3. `await store.save_turn(..., expected_version=plan.expected_version)`, then
   return the turn with `decision` as saved and `answer` set.
4. On `StoreConflict`, go back to step 1. Nothing is routed again.

After 5 conflicts, `record()` raises `StoreConflict` with the message
`"turn <message_id> not saved after 5 conflicts; calling record() again with
the same Turn is safe"`.

Any other exception from the store is raised unchanged. Whatever the store
committed stays committed, and a retry with the same `Turn` is safe.

`add_message()` runs `route()`, then
`await llm.areply(turn.messages)` if no `assistant_message` was given, then
`record()`. `areply` sends
`[{"role": "system", "content": system_prompt}, *messages]`, as `reply()`
does today (`llm.py:57`). It returns the recorded `Turn`, so the reply is `turn.answer`.
**Behaviour change:** a conflict now re-applies the decision instead of routing
again.

### 8. Store protocol (`branchy/stores/base.py`)

There is one `TreeStore` protocol (PEP 544, `runtime_checkable`). All of its
methods are coroutines:

```text
async load(thread_id) -> dict | None      # one consistent read
async version(thread_id) -> int
async save_turn(thread_id, tree_meta, nodes, stickers, *, expected_version) -> None
async list_threads() -> list[str]
async snapshot_all() -> dict
async global_version() -> int
async aclose() -> None
```

**Contract:**

- `load` reads `trees`, `nodes` and `stickers` in one read transaction, so it
  never mixes two versions. Its snapshot dict carries both `tree_id` and
  `thread_id`, with the same value.
- `save_turn` is atomic. It raises `StoreConflict` when the stored version is
  not `expected_version`.
- `StoreConflict(RuntimeError)` keeps its current signature. It takes no
  duplicate flag: a duplicate is found by the next `load`.
- The constructor of `BranchingChat` checks that `load` is a coroutine
  function. If it is not, it raises `TypeError`.

**Implementations:**

| Store | Module | Release | Notes |
|---|---|---|---|
| `SQLiteStore(path)` | `stores/sqlite.py` | 0.5.0 | `aiosqlite` |
| `MemoryStore()` | `stores/memory.py` | 0.5.0 | a dict; used for `store=None` and in tests; `load` returns a deep copy; grows without bound (for scripts and tests) |
| `PostgresStore(...)` | `stores/postgres.py` | 0.6.0 | psycopg 3 async, `[postgres]` extra |

The module `branchy/store.py` is removed. Imports come from `branchy.stores` or
from `branchy`.

### 9. `SQLiteStore` (aiosqlite)

- **Two connections,** both opened lazily with the current settings:
  `timeout=30`, `journal_mode=WAL`, `synchronous=NORMAL` and `foreign_keys=ON`.
  - **The write connection** has an `asyncio.Lock`. It serialises every
    `save_turn`, so two coroutines' `BEGIN IMMEDIATE` statements never
    interleave on one connection.
  - **The read connection** has its own `asyncio.Lock`. It serves `load`,
    `version`, `list_threads`, `snapshot_all` and `global_version`.

  WAL mode lets reads run while a write is in progress. So a viewer refresh
  never waits on a save, and a save never waits on a viewer refresh.
- **Transactions.**
  - `load` runs inside `BEGIN … COMMIT` on the read connection. It fetches
    the rows, and then builds the snapshot dict, including `json.loads` of
    each `routing` column, through `loop.run_in_executor`. At 500 messages
    that parse takes about 8 ms (Performance NFR). `PostgresStore` does the
    same.
  - `save_turn` runs inside `BEGIN IMMEDIATE`, then the version check, the
    inserts, the sticker rewrite and the version bump.
  - `COMMIT`, and the `ROLLBACK` on any `BaseException` (including
    `CancelledError`), are each awaited through `asyncio.shield`. A
    cancellation therefore never leaves the connection inside an open
    transaction.
  - A cancellation that arrives while `COMMIT` is running can still let the
    commit land. The contract is: either committed or not, the connection
    stays usable, and a retry with the same `Turn` is safe (G3).
- **Schema.** The schema is unchanged, so 0.4.0 files open as they are.
- **Schema version.**
  - `PRAGMA user_version` is set to 1 when it is 0, on the first save, so a
    read-only file (for example, the viewer on a mounted volume) is never
    written.
  - A file with a higher value is refused with `RuntimeError`. The message
    names the file's version and the highest version this release supports.
  - This marker is independent of the snapshot's `"schema": 1`.
- **Details settled in Step 6.**
  - Only the write connection sets `journal_mode=WAL` and
    `synchronous=NORMAL`. WAL mode is stored in the file, so the read
    connection needs neither, and reads never write.
  - The tables are created inside the first save's transaction, so a
    rolled-back first save leaves nothing behind. Reads on a file that does
    not exist yet see no threads, and do not create the file.
  - `BEGIN` is sent inside the `try`. aiosqlite runs every queued call in
    order, even when its caller was cancelled, so the shielded `ROLLBACK`
    also ends a transaction whose `BEGIN` was cancelled.
  - `snapshot_all` reads every thread in one read transaction.
  - `_before_commit()` is an empty coroutine called inside the save's
    transaction. The tests override it to hold a save open.

### 10. `PostgresStore` (0.6.0)

**Constructor:** `PostgresStore(conninfo=None, *, pool=None, schema="branchy", min_size=1, max_size=10, create_schema=True)`.

- **Connection.**
  - Pass exactly one of `conninfo` or `pool`; otherwise `ValueError`.
  - When branchy creates the pool (`AsyncConnectionPool`), it opens it lazily
    with `await pool.open()` and closes it in `aclose()`.
    - The first open is guarded by an `asyncio.Lock`, so concurrent first
      calls open it once.
    - The pool belongs to the event loop it was opened on (§1).
  - A pool passed in by the app is never closed by branchy.
  - `create_schema=False` skips the DDL, for deployments whose application
    role has no CREATE right. The schema is then created once with
    `python -m branchy.stores.postgres --create-schema <url>`.
- **Import.** psycopg is imported lazily. When the extra is missing, branchy
  raises `ImportError` with the text `install branchy-chat[postgres]`.
- **Tables.**
  - DDL (data definition statements). These are the SQLite columns with
    Postgres types:
    - `trees(tree_id TEXT PRIMARY KEY, seq BIGINT NOT NULL, version BIGINT NOT NULL, active_root_id TEXT, updated_at TIMESTAMPTZ)`.
    - `nodes(tree_id TEXT NOT NULL, message_id TEXT NOT NULL, parent_message_id TEXT, node_type TEXT NOT NULL, content TEXT NOT NULL, created_seq BIGINT NOT NULL, created_at TIMESTAMPTZ, tentative BOOLEAN NOT NULL DEFAULT FALSE, routing JSONB, PRIMARY KEY (tree_id, message_id))`,
      with the index `(tree_id, parent_message_id)`.
    - `stickers(tree_id TEXT NOT NULL, root_id TEXT NOT NULL, text TEXT NOT NULL, last_used_seq BIGINT NOT NULL, PRIMARY KEY (tree_id, root_id))`.
    - `meta(schema_version INT NOT NULL)`, seeded with one row holding 1.
  - All four live in their own schema, named with `psycopg.sql.Identifier`.
  - The DDL runs on first use inside `pg_advisory_xact_lock(hashtext('branchy:' || <schema>))`.
    Instances that start together therefore do not collide on
    `CREATE … IF NOT EXISTS`.
  - Column names stay `tree_id`. They are internal, and matching SQLite keeps
    the stores alike.
- **Load.** One `REPEATABLE READ READ ONLY` transaction.
- **Save.** One `READ COMMITTED` transaction, in this order:
  1. `INSERT` the `trees` row with `ON CONFLICT DO NOTHING`.
  2. `SELECT version … FOR UPDATE`, then check it.
  3. Insert the nodes, rewrite the stickers, and bump the version.

  The row lock serialises writers on one thread, and different threads never
  block each other.
- **Schema version.** A newer `meta.schema_version` is refused, in the same way
  as SQLite.

**`open_store(url) -> TreeStore`** chooses the store from the URL:

- a plain path or `sqlite:///path` gives `SQLiteStore`;
- `postgresql://` or `postgres://` gives `PostgresStore`.

It imports each store inside the function, to avoid a circular import. It does
no I/O.

### 11. LLM check split (`router/judge.py`) and client (`llm.py`)

- **`RoutingJudge(model_name=..., kinds=...)`.** The judge no longer holds a
  completion function.
  - `prepare(tree, message, decision, router) -> ReviewRequest | None`.
    - It returns `None` for FIRM and explicit decisions.
    - It catches its own errors. On error it returns a request whose `error`
      field is set, so the rules' placement is kept, as today.
  - `conclude(tree, decision, router, request, *, answer=None, error=None, latency_ms=None) -> RoutingDecision`.
    It holds today's parse-and-apply logic and records `llm.latency_ms` and
    `llm.error`. `route()` passes the time of the network call as
    `latency_ms`; without it, `conclude` uses the time since
    `request.started_at`.
  - `ReviewRequest` is a dataclass with these fields: `messages`, `options`,
    `started_at` and `error`.
- **`LiteLLMClient`** offers `async acomplete(messages, **overrides)` and
  `async areply(messages)`, both on `litellm.acompletion`.
- **Timeout.** `JUDGE_TIMEOUT_S = 10.0` moves to `llm.py`.
  - `route()` formats the error it passes to `conclude` with
    `llm.describe_error(exc)`.
  - A timeout becomes `"TimeoutError: timeout after 10.0 s"`.
  - Any other exception becomes `f"{type(exc).__name__}: {exc}"`, as
    `judge.py:176` does today.
- **`from_litellm(model, ..., async_=True)`** returns a
  `(RoutingJudge, acomplete)` pair. The pair is used by `eval/run.py`. Until
  Step 7, `async_=False` (the default) returns a judge with a sync
  `complete`, for `review()`.
- **Eval.** `eval/run.py --llm` calls `prepare`, an async cached completion and
  `conclude` under `asyncio.run`.

### 12. Async viewer

- **`ViewerCore.handle` becomes `async`.** Its snapshot and version providers
  are async callables. Page rendering runs in the executor.
- **`viewer_app(threads=None)`** returns the ASGI app, which awaits the
  providers.
- **Thread filter.** `viewer_app(threads=...)`, the constructor's
  `viewer_threads=` and the CLI's `--thread` all limit the viewer to the
  listed threads.
  - With a filter, the snapshot loads those threads one by one.
  - The version is the sum of their `version()`, so unrelated writes do not
    trigger a refresh.
  - On a `PostgresStore`, a filter is required everywhere (embedded and CLI).
    Without one, `viewer_app()` and `start_viewer()` raise `ValueError`. This
    avoids loading every conversation in the database every 2 s.
- **Standalone server.** `TreeViewer` is rebuilt on `asyncio.start_server`.
  It is a minimal HTTP/1.1 GET handler for the existing routes, with no new
  dependency and no threads.
  - `await chat.start_viewer()` runs it as a task on the chat's event loop. It
    stops when that loop ends, so it suits a program that runs one
    `asyncio.run(main())` for its whole life (§1).
  - `viewer=True` in the constructor starts it at the first awaited call of
    any method.
  - **Web-server detection.** 0.4.0 treats "an event loop is running" as a sign
    of a web server, and in an async-only library a loop is always running.
    `_web_server_detected()` therefore checks only for imported web-server
    modules (`uvicorn`, `hypercorn`, `gunicorn`, `daphne`, `granian`).
  - `viewer_policy="auto"` keeps the viewer off when one of those modules is
    loaded. A direct `await chat.start_viewer()` counts as `"allow"`.
- **Node lookup is per thread.** A message id is unique only within its thread,
  so the detail route becomes `/api/node?thread=<thread_id>&id=<message_id>`.
- **Escaping.** `page.py` escapes every id and label it inserts into HTML, as
  well as message text.
- **CLI.**
  - `python -m branchy.viewer --store <path-or-url> [--thread ID ...]` runs
    under `asyncio.run`.
  - The store is chosen in this order: `--store`, then `--db` (an alias), then
    `BRANCHY_STORE`. With none of these, the CLI exits with a usage error.
  - `--thread` (repeatable) sets the thread filter. It is required for
    `postgresql://` URLs.
  - In 0.5.0 the CLI accepts only `--db <path>`, still required, and runs
    under `asyncio.run`. `--store`, `BRANCHY_STORE` and `--thread` arrive in
    0.6.0.
- **JSON.** Snapshots keep the key `tree_id`, and gain `thread_id` with the
  same value. `page.py` reads `thread_id || tree_id`, `r.topics || r.threads`
  and `r.topic_id || r.thread_id`.
- **Labels.**
  - The page says "Topics" and "topic" for topics, where it says "Threads" and
    "thread" today (`page.py:346`).
  - It says "thread:" for a conversation, where it says "tree:" today
    (`page.py:234`).
  - The detail panel adds the rows "stale: yes" and
    "reclassified from: <ACTION>".
  - `explain()` prints `stale: yes (base v<n>, saved v<m>)` and
    `reclassified from: <ACTION>`.

- **Details settled in Step 7.**
  - `ViewerCore` takes an optional async `thread_provider(thread_id)`.
    `/api/node` loads only that thread through it, and the filtered
    provider returns `None` for a thread outside the filter, which gives 404.
  - The standalone server answers one request per connection
    (`Connection: close`), with a 30 s read timeout and 400 for a malformed
    request line.
  - The page keys nodes by thread and message id, and the address fragment
    that selects a node is `#<thread_id>/<message_id>`.
  - `export_viewer_html(path, thread_id=None)` writes one thread (the
    default thread when omitted).
  - In 0.5.0 a `store=` string that contains `://` raises `ValueError`;
    URLs arrive with `open_store()` in 0.6.0.
  - `add_message()` on a replayed turn returns the stored turn without
    calling the model.

### 13. Logging

Events go to the `branchy` logger as `logger.<level>(event, extra=fields)`.
Message content is never logged.

| Event | Level | Fields |
|---|---|---|
| `route.decided` | DEBUG | `thread_id`, `message_id`, `action`, `confidence`, `decided_by` |
| `route.replayed` | INFO | `thread_id`, `message_id` |
| `check.failed` | WARNING | `thread_id`, `message_id`, `error` |
| `record.saved` | DEBUG | `thread_id`, `message_id`, `saved_version` |
| `record.duplicate` | INFO | `thread_id`, `message_id`, `answer_matches` |
| `record.stale` | INFO | `thread_id`, `message_id`, `base_version`, `saved_version`, `reclassified_from` |
| `record.conflict_retry` | INFO | `thread_id`, `message_id`, `attempt` |
| `record.gave_up` | WARNING | `thread_id`, `message_id`, `attempts` |

### 14. Releases

| Release | Contents |
|---|---|
| Before 0.5.0 | Test CI; rules-only eval baseline gate |
| 0.5.0 (breaking) | async-only `BranchingChat`; `Turn`; `route`/`record`; `core.py`; re-apply conflict policy; message-id idempotency; id format check; bounded router memo; `TreeStore` async protocol; `SQLiteStore` (aiosqlite, two connections); `MemoryStore`; judge split; async viewer with thread filter and per-thread node lookup; viewer CLI with `--db`; public rename; logging |
| 0.6.0 | `PostgresStore`; `[postgres]` extra; `open_store()` and URL strings in `store=`; viewer CLI `--store`/`--thread`/`BRANCHY_STORE`; Postgres CI job |

## Risks and known limits

| Risk or limit | Impact | Mitigation | Residual |
|---|---|---|---|
| Every call loads and parses the whole thread (no cache) | Latency and CPU grow with conversation length | Loads are one indexed read; parsing runs in the executor; the router memo keeps per-message features; Step 1 measures the cost and sets the trigger below | Revisit a cache or incremental load (`created_seq > n`, possible on the current schema) if the trigger fires |
| Router memo memory | Up to `memo_size` messages' terms and embeddings held per process | Bounded LRU (§5) | Size set by `memo_size` |
| SQLite has one write connection per process | Saves from one process queue behind each other | Saves are short; reads use a second connection (§9) | Accepted; several processes need Postgres |
| `MemoryStore` grows with every turn | Memory in long-running processes | Documented as for scripts and tests | Use SQLite or Postgres in servers |
| One event loop per chat object | `asyncio.run` per call breaks the store, pool and viewer | `RuntimeError` on a second loop (§1); README shows one `asyncio.run(main())` | Low |
| Caller-supplied ids | Script injection in the viewer; ids colliding across threads | Id format check (§1); escaping and per-thread lookup (§12) | Low |
| Every save rewrites the thread's sticker rows | Write cost grows with the number of topics | None now | Accepted; upsert only changed rows later |
| Sustained contention on one thread uses up the 5 attempts | `record()` raises `StoreConflict` | The error says a retry is safe; `record.gave_up` is logged | Caller retries |
| Executor CPU competes with the loop under the GIL | Other requests slow during routing | One executor hop per step; no CPU on the loop | Accepted |
| Postgres connections across many instances | Pool exhaustion | `max_size` setting; an app can pass its own pool | Deployment sizing |
| Viewer has no authentication | It shows conversation content | `--thread` required on Postgres; README warning | Development tool only |
| Breaking change for 0.4.0 users | Code must be updated | CHANGELOG migration notes; the database is unchanged | Accepted by author |
| The judge split changes failure handling | A check error could escape | `prepare` catches its errors; only the network call is timed out; tests cover the timeout and error paths | Low |

## Alternatives Considered

Each alternative below gives the author's reason for rejecting or deferring it.

### A. Keep a sync API next to the async one

- **Pros:** existing callers keep working.
- **Cons:**
  - Every decision path needs two drivers.
  - Two store protocols, and two SQLite stores.
  - Contract tests have to run over both.
  - A viewer has to work with both kinds of store.
- **Rejected:** two code paths double the store and test surface. Sync callers
  can use `asyncio.run()`.

### B. A thread wrapper around a sync core

- **Pros:** the least code.
- **Cons:**
  - Each in-flight call holds a thread for up to 10 s during the check.
  - The default executor has `min(32, cpus+4)` threads.
  - So when checks time out, throughput falls to roughly the pool size divided
    by 10 s.
- **Rejected:** that throughput limit under check timeouts.

### C. A per-conversation tree cache with locks (revision 1)

- **Pros:** fewer loads on a single instance.
- **Cons:**
  - Locks can be lost when an entry is evicted.
  - `route()` held a lock across the check.
  - A cancelled save left a wrong cache.
  - With `store=None`, eviction lost data.
  - On autoscaled deployments most calls reload anyway.
- **Rejected for now:** these correctness risks come with no measured need.
  Copy-on-write snapshots are the shape to use if a cache is added later.

### D. Run CPU work directly on the event loop

- **Pros:** simpler.
- **Cons:** each request stalls all the others for the routing time (10–25 ms
  at the eval sets' conversation sizes) plus the parse time.
- **Rejected:** it breaks G6.

### E. Rename internal names too (`TopicRouter`, `TopicScore`, `RouterState` fields)

- **Pros:** one vocabulary inside the code.
- **Cons:**
  - Changes `judge.py`, `eval/run.py`, `eval/summary.py`, `conftest.py` and
    tests.
  - Callers gain nothing from it.
- **Deferred:** internal names can change in a later release.

### F. Route again after a write conflict (0.4.0 behaviour)

- **Cons:** the model has already answered from the first history, so routing
  again can store a parent the answer was not written for.
- **Rejected:** it breaks G4.

### G. A new `external_id` column for idempotency

- **Cons:** needs a migration.
- **Rejected:** the existing `(tree_id, message_id)` primary key gives the same
  guarantee when the caller supplies the user message id.

### H. Replace SQLite with Postgres

- **Cons:** every user would need a database server.
- **Rejected:** it breaks G8.

### I. Stop storing derived data, or keep an append-only turn log

- **Cons:** both need a schema version bump and a data migration, and both
  break existing stores.
- **Rejected:** the current schema is kept, with no migration.

### J. A LangGraph module or middleware

- **Cons:** branchy would depend on LangChain's middleware API. Changes there
  would force branchy releases.
- **Rejected:** the `langgraph` extra was added and then removed (commit
  `c3f7f84`). The README shows examples instead.

### K. A rules-only switch for the LLM check

- **Cons:** reverses ADR 0004. On the project set (67 turns; README accuracy
  table; `eval/summary.py`), rules alone place 94.0% correctly against 98.5%
  with the check.
- **Rejected:** it would reverse ADR 0004.

### L. Deferred review (`turn.resolve`) and runner-up context

- **Cons:**
  - A larger `Turn` API.
  - More tokens per call.
  - No eval metric exists for it yet.
- **Deferred:** until an eval measures topic-return errors with the extra
  context.

## Non-Functional Requirements

- **Security and privacy**
  - `thread_id` and `message_id` are checked against a fixed character set
    (§1), and the viewer escapes everything it prints (§12).
  - Postgres credentials can come from `BRANCHY_STORE`.
  - branchy never logs a connection string or any message content.
  - The LLM check sends excerpts of up to 300 characters per reply to the
    provider, as today.
- **Performance**
  - 0.4.0 routing took 10–25 ms of CPU per message on the eval sets'
    conversations (up to 120 messages), with a tree kept in memory. Without a
    cache, each call also parses the thread. Each `record()` also rebuilds the
    stickers.
  - **Measured on 0.4.0 code (Step 1, `tools/bench_calls.py`).** Setup: one
    thread, 4 vCPUs (x86_64). Each figure is wall-clock ms, median / p95.
    "Route call" is the JSON parse of the snapshot, then `from_dict`, then
    `route`. "Record call" is the JSON parse, then `from_dict`, then adding the
    turn and `refresh_stickers` on a fresh tree.

    | Messages | JSON parse | `from_dict` | route | Route call | Record call | 0.4.0 route (tree in memory) |
    |---|---|---|---|---|---|---|
    | 50 | 0.3 / 0.4 | 0.1 / 0.1 | 5.5 / 5.9 | 6.8 / 10.2 | 1.6 / 2.3 | 6.2 / 7.8 |
    | 120 | 1.2 / 1.6 | 0.2 / 0.3 | 6.7 / 7.1 | 8.4 / 9.3 | 5.9 / 6.0 | 6.8 / 7.1 |
    | 500 | 8.2 / 10.8 | 1.2 / 1.3 | 13.3 / 13.8 | 25.2 / 50.3 | 23.0 / 29.1 | 14.3 / 20.6 |

    At 500 messages the median per call is about half the cache trigger
    below. The p95 of a route call is at the trigger. Parsing the JSON is
    the largest added cost: it parses every node's stored routing record.
    The store therefore builds the snapshot dict, including `json.loads` of
    the `routing` column, in the executor and not on the event loop (§9).
    Re-measure on 0.5.0.
  - **Trigger to revisit a cache:** more than 50 ms of CPU per call at 500
    messages, as measured by `tools/bench_calls.py` on 0.5.0.
  - The LLM check typically takes about 1 s, and at most 10 s. It runs only on
    TENTATIVE placements: 31% of turns on the project set (README accuracy
    table).
  - Each `route()` does one store load. Each `record()` does one load and one
    save per attempt.
- **Rollout and rollback**
  - No database migration in either release.
  - 0.5.0 sets `PRAGMA user_version = 1`, which 0.4.0 ignores.
  - Rolling back to 0.4.0 keeps the file readable. Records written by 0.5.0
    use `topic_id`/`topics`, so the 0.4.0 viewer shows no topic table for
    them. Routing is unaffected.

## Future Improvements

- **A tree cache made of copy-on-write snapshots, or incremental loads,** if
  measurements show that loads dominate.
- **Upsert only the changed sticker rows.**
- **Rename the internal names** (Alternative E).
- **A caller-supplied completion function** for the check.
- **A delete API.**

## Detailed Implementation Plan

There are 12 steps.

- Step 1 comes before 0.5.0.
- Steps 2 to 9 make up 0.5.0.
- Steps 10 to 12 make up 0.6.0.

Every step ends with `uv run pytest` passing and with
`uv run python eval/summary.py --check-baseline eval/baseline.json` exiting 0.

The 0.5.0 steps run in this order:

- Steps 2 to 6 only add code next to the existing sync code.
- Step 7 is the single switch to async: it replaces the old code and deletes it
  in one go.

Each step adds the dependencies it first imports and runs `uv lock`. The
interfaces are defined in the Technical Plan, and the steps refer to them by
section (§).

### Step 1: Test CI, eval baseline and cost measurement (before 0.5.0)

- **`eval/summary.py` (Modify):**
  - Add `--write-baseline PATH` and `--check-baseline PATH`, built on the
    existing `SETS` grouping (lines 26–29).
  - Write and compare `{"<set name>": {"exact": n, "loss": n, "tent": n}}` for
    the bundled sets only. The TopiOCQA sets are skipped, because they are
    git-ignored.
  - Exit with status 1 on any difference.
  - Using `--llm` together with either baseline flag is a usage error.
  - Update the docstring at lines 8–9.
- **`eval/baseline.json` (Create):** run
  `uv run python eval/summary.py --write-baseline eval/baseline.json` on
  0.4.0.
- **`eval/README.md` (Modify):** document both flags.
- **`makefile` (Modify):** `eval` runs with `--check-baseline eval/baseline.json`.
- **`tools/bench_calls.py` (Create):** builds synthetic threads of 50, 120 and
  500 messages from the eval scenarios. It times two paths:
  - `from_dict` + `derive_state` + `route`;
  - `from_dict` + apply + `refresh_stickers`.

  It prints the median and p95 in milliseconds. Run it on 0.4.0 now, and put
  the numbers in the Performance NFR.
- **`.github/workflows/tests.yml` (Create):** on push and pull request, run:
  1. `astral-sh/setup-uv` with Python 3.12;
  2. `uv sync`;
  3. `uv run pytest`;
  4. `uv run python eval/summary.py --check-baseline eval/baseline.json`.

### Step 2: Rename the public names

- **`src/branchy/router/router.py` (Modify):**
  - In `RoutingDecision`, rename `thread_id` to `topic_id` and `threads` to
    `topics`, with `validation_alias=AliasChoices(new, old)`.
  - Add the §3 fields with their types and defaults.
  - Change the call sites at line 276 and lines 553–554 to `topic_id=` and
    `topics=`.
- **`src/branchy/router/judge.py` (Modify):**
  - `options()` reads `decision.topics`.
  - Line 194 passes `topic_id` to `model_copy(update=...)`.
  - The parser argument `n_threads` becomes `n_topics`.
- **`src/branchy/display.py` (Modify):** `explain()` prints `topics:`, and the
  `stale` and `reclassified from` lines in the §12 format.
- **`src/branchy/viewer/page.py` (Modify):**
  - Read `r.topics || r.threads` and `r.topic_id || r.thread_id` (lines
    345–348).
  - Change the "Threads"/"thread" labels to "Topics"/"topic" (line 346).
- **`tests/test_router.py` (Modify):** lines 160–184 map `topic_id` and
  `topics`.
- **`tests/test_judge.py` (Modify):** add a test that an LLM override changes
  `topic_id`.
- **`tests/test_routing_compat.py` (Create):** a 0.4.0 routing dict with
  `thread_id`/`threads` loads, and its dump uses the new keys.

### Step 3: Bounded router memo

- **`src/branchy/router/router.py` (Modify):**
  - `ThreadRouter(config, data, memo_size=10_000)`.
  - `_features` becomes a `collections.OrderedDict` LRU of `memo_size`
    entries, guarded by a `threading.Lock` (§5). The unused `_bg_cache` is
    removed.
  - Add `terms_of(thread_id, message_id, text) -> list[str]`, which has the
    same bound. Both memos are keyed by `(thread_id, message_id)`.
- **`src/branchy/tree.py` (Modify):** `refresh_stickers(terms_of=None)` uses
  the given function when it is passed, and the per-tree `_terms_cache`
  otherwise. The sync chat keeps working.
- **`tests/test_router.py` (Modify):** after routing more messages than
  `memo_size`, the memo holds `memo_size` entries and the decisions are
  unchanged; the same message id in two threads does not share features;
  `refresh_stickers(terms_of=router.terms_of)` gives the default stickers.

### Step 4: Judge split and async LLM client, added alongside the old code

- **`src/branchy/router/judge.py` (Modify):** add `ReviewRequest`, `prepare`
  and `conclude` as in §11.
  - `review()` is temporarily rewritten as `prepare` + `complete` + `conclude`,
    so the sync chat is unchanged. It is deleted in Step 7.
  - `from_litellm` gains a keyword, `async_=True`, which returns the
    `(judge, acomplete)` pair.
  - `RoutingJudge(complete=None, ...)`: `complete` becomes optional; only
    `review()` uses it. `ReviewRequest` is exported from `branchy.router`.
- **`src/branchy/llm.py` (Modify):**
  - Add `acomplete` and `areply` (§7, system prompt first).
  - Add `JUDGE_TIMEOUT_S = 10.0` (moved from `chat.py`) and
    `describe_error(exc, timeout=JUDGE_TIMEOUT_S)`.
  - `complete` and `reply` stay until Step 7.
- **`tests/conftest.py` (Modify):** `FakeLLM` also patches
  `litellm.acompletion`, through an `async def` wrapper that shares the
  recorded calls and takes an optional `delay`. `histories()` keeps its
  `m[1:-1]` slicing, because `areply` still sends the system message first.
- **`tests/test_judge.py` (Modify):** add tests for `prepare`/`conclude`:
  - a timeout error is stored as `llm.error`;
  - an exception inside `prepare` returns a request with `error` set, and
    `conclude` keeps the rules' placement.

### Step 5: `Turn` and `core.py`

- **`src/branchy/turn.py` (Create):**
  - `Turn`, as in §2.
  - `to_history(tree, target_id)`, extracted from `chat.py` lines 219–225.
  - `check_id(value)`, which applies the §1 id pattern.
- **`src/branchy/tree.py` (Modify):**
  - `add_message` gains `user_message_id: Optional[str] = None`. It raises
    `ValueError` if that id exists. The check runs before `seq` is incremented
    (line 32).
  - `to_dict()` adds `thread_id` next to `tree_id`.
- **`src/branchy/core.py` (Create):** `RoutePlan`, `RecordPlan`,
  `plan_route`, `finish_route` and `plan_record`, as in §6.
  `refresh_stickers` is called with `router.terms_of`.
- **`tests/test_core.py` (Create):** pure sync tests that use
  `ConversationTree` snapshots and no store. Each case asserts one of these:
  - replay with the same prompt returns the stored turn, with the stored
    `history`, `decision` and `base_version`;
  - the same id with a different prompt, or an assistant node's id, raises
    `ValueError`;
  - `tree.add_message(user_message_id=<existing>)` raises `ValueError` and
    leaves `seq` unchanged;
  - explicit placement keeps `decided_by="explicit"`, including after a stale
    re-apply;
  - a stale `CONTINUE` whose parent gained a child becomes `FORK`, with
    `reclassified_from="CONTINUE"` and `saved_version = expected + 1`;
  - a stale turn whose action does not change gets `stale=True` and
    `reclassified_from=None`;
  - an unknown or non-assistant target raises `ValueError`;
  - a duplicate record returns the stored answer;
  - an id outside the §1 pattern raises `ValueError`.

### Step 6: Async stores, added alongside `store.py`

- **`pyproject.toml` (Modify):**
  - Add `aiosqlite>=0.20` to `dependencies`.
  - Set `dev = ["pytest>=8", "anyio>=4"]`.
  - Run `uv lock`.
- **`src/branchy/stores/__init__.py` (Create):** export `TreeStore`,
  `StoreConflict`, `SQLiteStore` and `MemoryStore`.
- **`src/branchy/stores/base.py` (Create):**
  - The async `TreeStore` protocol (§8).
  - `StoreConflict`, which is re-exported from `branchy.store` until Step 7 so
    that both modules raise the same class.
- **`src/branchy/stores/sqlite.py` (Create):** as in §9. The SQL is copied
  from `store.py`, and the snapshot dict carries `thread_id`.
- **`src/branchy/stores/memory.py` (Create):** as in §8.
- **`tests/test_store_contract.py` (Create):**
  - A fixture `store`, parametrised over `SQLiteStore(tmp_path / "s.db")` and
    `MemoryStore()`, with `@pytest.mark.anyio`.
  - The cases:
    - each protocol method;
    - a version conflict;
    - a fresh thread;
    - `aclose`;
    - a load concurrent with a save returns either the old version or the new
      one, never a mix;
    - two concurrent `save_turn` calls on different threads both succeed.
  - SQLite-only cases:
    - a save cancelled during the transaction, paused with an
      `asyncio.Event` hook inserted in a test subclass, leaves the database
      either committed or unchanged, and the next save succeeds;
    - a file with `user_version` 2 is refused;
    - a read-only file opens for loads without a write;
    - a viewer-style `snapshot_all` runs while a save is held open.

### Step 7: Switch to async

This one step replaces the sync code and deletes it. It ends with
`uv run pytest` and the baseline check passing.

- **`src/branchy/chat.py` (Rewrite):** implement the API in §1, using the flow
  in §7, the executor rule in §5 and the logging in §13.
  - Check the ids, check the store type (§8), bind to one event loop (§1),
    and parse `store=` strings.
  - Remove `_sync`, `_reload`, `_add_and_persist`, `_apply`, `_save`, `tree`,
    `last_*` and `close`.
- **`src/branchy/store.py` (Delete).**
- **`src/branchy/router/judge.py` (Modify):** delete `review()` and the
  completion-function argument.
- **`src/branchy/llm.py` (Modify):** delete `complete` and `reply`.
- **Viewer:**
  - **`src/branchy/viewer/core.py` (Modify):**
    - Make `handle` async (§12), and add the thread filter.
    - Node lookup becomes `/api/node?thread=&id=`.
    - Add `thread_id` in `_normalise` and `_node_detail`.
    - Change `_NEW_CONVERSATION` (line 10).
  - **`src/branchy/viewer/asgi.py` (Modify):** await the providers.
  - **`src/branchy/viewer/server.py` (Rewrite):**
    - Rebuild `TreeViewer` on `asyncio.start_server`, with `async start()`,
      `async stop()` and `async serve_forever()`. Keep the port fallback.
    - `_web_server_detected` checks only the imported server modules (§12).
      Update its docstring.
  - **`src/branchy/viewer/page.py` (Modify):**
    - Read `thread_id || tree_id` (lines 183, 227, 450).
    - Change the "thread:" label (line 234) and the new-conversation text
      (line 418), keeping them the same as `core.py`.
    - Node requests send `thread`.
    - Escape every inserted id, label and text.
    - Add the stale rows to the detail panel.
  - **`src/branchy/viewer/wsgi.py` (Delete).**
  - **`src/branchy/viewer/__init__.py` (Modify):** remove `wsgi_app`.
  - **`src/branchy/viewer/__main__.py` (Modify):** keep only `--db`, still
    required, and run under `asyncio.run(main())`. It imports
    `from ..stores import SQLiteStore`, awaits `viewer.start()` and then
    `viewer.serve_forever()`, and in `finally` awaits `viewer.stop()` and
    `store.aclose()`.
- **`src/branchy/__init__.py` (Modify):** set `__all__` to:
  - `BranchingChat`, `ConversationTree`, `MemoryStore`, `RouterConfig`,
    `RoutingDecision`, `SQLiteStore`, `StoreConflict`;
  - `ThreadRouter`, `TreeStore`, `TreeViewer`, `Turn`, `asgi_app`,
    `render_static_html`.

  `wsgi_app` is removed.
- **Eval:**
  - **`eval/run.py` (Modify):**
    - `cached_judge` returns `(judge, acomplete, save)`.
    - `run()` becomes `async def run(...)`. For each TENTATIVE decision it
      calls `prepare`, `await acomplete`, then `conclude`.
    - `main()` calls `asyncio.run(run(...))`.
  - **`eval/summary.py` (Modify):** call `asyncio.run(run(...))` and unpack the
    new `cached_judge` result.
- **`tests/conftest.py` (Modify):** remove the sync `litellm.completion` patch.
- **`tests/test_chat_and_viewer.py` (Modify):**
  - Port to `@pytest.mark.anyio`, `await` and `thread_id=`.
  - Rewrite `test_reload_from_store_routes_identically` to read the tree with
    `ConversationTree.from_dict(await store.load(...))`.
  - Rewrite the viewer tests:
    - ASGI calls use a hand-built scope, receive and send, with no new
      dependency;
    - one test covers the asyncio server;
    - `viewer=True` with policy `auto` starts the viewer under
      `asyncio.run` when no server module is imported;
    - a 0.4.0 snapshot that has only `tree_id`/`threads` renders;
    - an id containing `<script>` is rejected by `route()`;
    - two threads with the same `message_id` return their own node details.
  - Remove `test_failed_save_leaves_no_unsaved_turn_in_memory`. With no
    in-memory state the scenario cannot happen, and the 5-conflicts test
    below covers what replaces it.
- **`tests/test_judge.py` (Modify):** port
  `test_chat_reviews_only_tentative_decisions` and
  `test_chat_keeps_rules_when_review_fails` (lines 87–110) to
  `turn = await chat.add_message(...)` and `turn.decision`.
- **`tests/test_route_record.py` (Create):** a fixture `store` parametrised over
  `MemoryStore` and `SQLiteStore`, and `PostgresStore` from Step 10. The cases:
  - `route` writes nothing;
  - `history` and `messages` have the expected content;
  - `record` keeps `decided_by`;
  - replay;
  - a duplicate `record` returns the stored answer and logs
    `answer_matches=False`;
  - a forced conflict (another save between `route` and `record`) re-applies;
  - 5 conflicts raise `StoreConflict` with the §7 message and store nothing;
  - a store error that is not a conflict propagates, and a retry stores the
    turn once;
  - a `Turn` round-trips through `model_dump()` and is recorded by a second
    chat object;
  - `add_message` returns `turn.answer`;
  - two threads on one object stay separate;
  - a slow fake check does not block another coroutine;
  - cancellation during the check stores nothing;
  - a call from a second event loop raises `RuntimeError`;
  - `explain(turn)` shows the stale lines;
  - `caplog` sees `record.stale` and `record.gave_up`.
- **`examples/terminal.py` (Modify):** wrap the loop in
  `asyncio.run(main())`.
  - Read input with `await asyncio.to_thread(input, "> ")`, so the viewer task
    keeps running.
  - Keep the last `Turn` in a local variable. Print `turn.answer`, then
    `turn.history`. Run `/why` as `await chat.explain(turn)`.

### Step 8: Example and docs

- **`examples/openai_sdk.py` (Create):** about 30 lines:
  - one `asyncio.run(main())`;
  - one `BranchingChat`;
  - for each input line: `route`, a call through the async OpenAI SDK, then
    `record`.

  It reads `LLM_MODEL`, `LLM_API_KEY` and `LLM_API_BASE`, as `terminal.py`
  does, and uses them for both branchy and the OpenAI client. It is not run in
  CI.
- **`README.md` (Modify):** every code block becomes async inside one
  `asyncio.run(main())`. These sections also change:
  - **Dependencies:** add `aiosqlite` (line 31).
  - **Quick start:** lines 37–50.
  - **Glossary row:** line 97.
  - **"Placing a message yourself":** lines 132–139.
  - **"Inspecting a placement":** lines 141–151. Use `turn.decision` and
    `await chat.explain(turn)`.
  - **Viewer:**
    - drop `kind="wsgi"` (line 178);
    - `async with` replaces `close()` (lines 184–188);
    - `export_viewer_html` is awaited (line 203);
    - the `--db` example (line 209);
    - the thread filter;
    - the id escaping.
  - **Storage:** lines 214–231. Describe re-apply instead of "re-routes and
    retries once", remove `tree_id=` (line 218), and add the one-event-loop
    rule.
  - **The `threads` field:** line 274 becomes `topics`.
  - **New section "Using branchy with your own agent SDK":**
    - the loop;
    - the `Turn` fields;
    - the vocabulary;
    - one object and one event loop per app;
    - the id format;
    - retries with `message_id`;
    - a LangGraph sketch and an OpenAI SDK sketch. (Step 8 settled the
      LangGraph sketch as `route()` before `agent.ainvoke` and `record()`
      after it, not `wrap_model_call`: that hook runs on every model call
      of a tool loop, and branchy routes once per user message.)
    - a FastAPI lifespan example;
    - the accuracy limit, repeating the existing README figure: on TopiOCQA's
      interleaved conversations, 48% of topic returns were placed correctly
      (README lines 239–240). Point to `reply_to=` and `new_topic=`.
  - **"Design decisions" table:** add a 0005 row.
  - **Development:** mention `--check-baseline`.
- **`decisions/0001-message-tree-and-placement.md` (Modify):** add a blockquote
  amendment note directly under the 0004 note at line 65. It says that
  "thread" in ADRs 0001–0004 means a topic from 0.5.0, and that explicit
  placement now goes through `route()`.

### Step 9: Release 0.5.0

- **`CHANGELOG.md` (Modify):** rename `[Unreleased]` to `[0.5.0] - <date>`.
  - Replace the existing Fixed entry, which describes an in-memory tree that
    no longer exists.
  - Add these sections:
    - **Breaking:** every item in §1 "Changed or removed", with a
      before/after migration snippet.
    - **Added.**
    - **Changed:** the conflict policy.
- **`pyproject.toml`, `uv.lock` (Modify):** set the version to `0.5.0` and run
  `uv lock`.
- **Publish:** run the "Create Release Tag" workflow
  (`.github/workflows/create-release.yml`, `workflow_dispatch`) with
  `version=0.5.0`.
  - It checks `pyproject.toml` and creates tag `v0.5.0` and the GitHub
    release.
  - Publishing that release triggers `publish-pypi.yml`.

### Step 10: `PostgresStore` (0.6.0)

- **`pyproject.toml` (Modify):**
  - Add the extra `postgres = ["psycopg[binary]>=3.2", "psycopg-pool>=3.2"]`.
  - Set `dev = ["pytest>=8", "anyio>=4", "branchy-chat[postgres]"]`.
  - Run `uv lock`.
- **`src/branchy/stores/postgres.py` (Create):** as in §10, including the
  `__main__` with `--create-schema`.
- **`src/branchy/stores/base.py` (Modify):** add `open_store()` (§10).
- **`src/branchy/stores/__init__.py` (Modify):** add `PostgresStore` and
  `open_store` to the exports. `PostgresStore` is imported lazily through a
  module-level `__getattr__`, so psycopg is not needed without the extra.
- **`src/branchy/__init__.py` (Modify):** add `open_store` to `__all__`.
- **`src/branchy/chat.py` (Modify):** a `store=` string that contains `://`
  goes through `open_store()` (§1).
- **`tests/test_store_contract.py` and `tests/test_route_record.py`
  (Modify):** add `PostgresStore` to both `store` fixtures when
  `BRANCHY_TEST_POSTGRES_DSN` is set. Each test uses a fresh schema.
- **`tests/test_two_process.py` (Create):** runs on `SQLiteStore` (a file under
  `tmp_path`) and on `PostgresStore` when the DSN is set.
  - **Setup:** the worker function `_worker(store_url, cmd_q, out_q)` runs in
    `multiprocessing.get_context("spawn")`. In the child it installs an async
    fake on `litellm.acompletion`.
  - **Prompts:** a Docker exchange that the router places as a FIRM
    `CONTINUE`, so no check runs. The test asserts this before it starts, as a
    guard. Before writing the test, pick the prompts from
    `eval/scenarios/handwritten.json` and confirm the FIRM `CONTINUE` with the
    `Script` helper in `tests/conftest.py`.
  - **Steps:**
    1. Seed the thread with two turns.
    2. Child A routes "how do I write a Dockerfile" and sends
       `turn.model_dump()` to `out_q`.
    3. The parent routes and records a turn under the same parent.
    4. The parent sends `record` to A over `cmd_q`.
    5. A records.
  - **Asserts:**
    - A's user node is under its original target;
    - `stale=True` and `reclassified_from="CONTINUE"`;
    - each message is stored once.
- **Also in `tests/test_store_contract.py`:** two `PostgresStore` instances
  started together on an empty schema both succeed.
- **Settled while implementing Step 10:**
  - **The two-process test:**
    - It seeds one turn, not two: one assistant tip is enough for a `CONTINUE`
      that turns into a `FORK`.
    - The child gets a picklable store spec, `("sqlite", path)` or
      `("postgres", schema)`, not a URL. A URL cannot name the per-test
      Postgres schema.
    - The prompt "How do I add a healthcheck to the container?" routes as a
      TENTATIVE `CONTINUE`, so the guard rejected it. The child now sends
      "How many gunicorn workers should the Flask container run?" and the
      parent sends "Should the Docker base image be alpine instead of slim?".
      Both are FIRM `CONTINUE`s on A1.
    - When an assert fails, the child is killed after one second instead of
      waiting for `record`.
  - **The viewer on `PostgresStore`:** it has no "every thread" view.
    `PostgresStore.requires_thread_filter` is `True`, and `_providers(None)`
    raises `ValueError`. `BranchingChat(viewer=True)` without
    `viewer_threads` raises it in the constructor, not at the first call.
  - **More `PostgresStore`-only tests in `tests/test_store_contract.py`:**
    - concurrent saves on one thread: one wins, one gets `StoreConflict`;
    - a newer schema version is refused;
    - `create_schema=False` needs the tables;
    - a pool passed in is not closed;
    - exactly one of `conninfo` and `pool` is required.
  - **Test helpers in `tests/conftest.py`:** `STORE_KINDS`,
    `open_test_store()`, `fresh_pg_schema()` and `drop_pg_schema()`.

### Step 11: Viewer CLI (0.6.0)

- **`src/branchy/viewer/__main__.py` (Modify):** add the following, as in §12:
  - `--store`;
  - `--db` as an alias, no longer `required=True`;
  - the precedence `--store`, then `--db`, then `BRANCHY_STORE`, with a usage
    error when none is given;
  - `--thread`, which is required for Postgres.
- **`src/branchy/viewer/server.py` (Modify):** update the docstring at lines
  22–23, which says there is only one env var.
- **`tests/test_viewer_cli.py` (Create):** cover the precedence, the usage
  error, and the refusal of Postgres without `--thread`.
- **Settled while implementing Step 11:**
  - **Shared thread filter:** the filter moved from `BranchingChat._providers`
    to `branchy/viewer/providers.py` (`store_providers(store, threads,
    hint=...)`), so the CLI and the embedded viewer use the same code. Only
    the hint in the error differs: `pass --thread ID` in the CLI.
  - **Usage errors:** the CLI turns these into usage errors (exit status 2),
    all before any connection is opened:
    - no store given;
    - an unsupported URL;
    - a bad `--thread` id;
    - Postgres without `--thread`;
    - psycopg not installed.
  - **Password hiding:** the start-up line prints the store with the
    password replaced by `***`.
  - **Creating tables:** the CLI opens Postgres with the default
    `create_schema=True`, like the app. Pointed at an empty database, it
    creates the tables and shows nothing.

### Step 12: Postgres CI and release 0.6.0

- **`.github/workflows/tests.yml` (Modify):** add a `postgres` job with a
  `postgres:16` service. It sets `BRANCHY_TEST_POSTGRES_DSN` and runs
  `uv sync --extra postgres` and `uv run pytest`.
- **`README.md` (Modify):** in Storage, explain how to choose between SQLite
  and Postgres, and cover Postgres setup: connection string or pool, the
  schema, `create_schema=False` with `--create-schema`, and `BRANCHY_STORE`.
  In the viewer section, cover `--store` and `--thread`.
- **`CHANGELOG.md`, `pyproject.toml`, `uv.lock` (Modify):** add a 0.6.0
  section, set the version to 0.6.0, and run `uv lock`.
- **Publish:** run the "Create Release Tag" workflow with `version=0.6.0`, as
  in Step 9.
- **Settled while implementing Step 12:**
  - **The `postgres` CI job:** the `postgres:16` service waits on a
    `pg_isready` health check. The DSN in the workflow names a throwaway
    database in the service container, so it is not a secret.
  - **Import path in the README:** the README imports `PostgresStore` from
    `branchy.stores`. It is not exported from `branchy`, so `import branchy`
    never needs psycopg.
  - **Checking the wheel:** a wheel installed without the extra imports, and
    `open_store("postgresql://...")` raises the "install
    branchy-chat[postgres]" `ImportError`. The viewer command turns that error
    into a usage error.
  - **Publishing:** 0.5.0 and 0.6.0 are both unpublished. The release workflow
    runs from the default branch, so both tags wait for this branch to be
    merged.

### Amendment after Step 12: storage options (author decision)

The author narrowed storage before the release. ADR 0005, item 7, records the
decision. Where earlier sections of this design describe `MemoryStore`,
`store=None`, `store=<path>`, a store object passed in, `open_store()` as
public API, `create_schema=False`, a pool argument or `--create-schema`, this
amendment replaces them.

- **`BranchingChat(postgres_url=None)` replaces `store=`.**
  - `None` gives `SQLiteStore` in `.branchy/branchy.sqlite3`, resolved
    against the working directory when the object is built. The full path is
    logged once (`store.sqlite`, INFO).
  - A `postgresql://` or `postgres://` URL gives `PostgresStore` in the
    `branchy` schema.
  - Anything else raises `ValueError`.
- **`PostgresStore(conninfo, *, schema="branchy", min_size, max_size)`.** It
  always runs its `CREATE ... IF NOT EXISTS` statements under the advisory
  lock on first use, then checks the schema version. The `pool=` and
  `create_schema=` arguments, `create_schema()` and the
  `python -m branchy.stores.postgres` command are removed. `schema=` stays
  for the tests, which use one schema per test.
- **Removed:**
  - `stores/memory.py`;
  - the public exports `MemoryStore`, `SQLiteStore`, `TreeStore` and
    `open_store` from `branchy`.

  `branchy` still exports `StoreConflict`. `branchy.stores` stays importable
  but is internal.
- **The viewer command** keeps `--store FILE_OR_URL`, `--db`, `BRANCHY_STORE`
  and `--thread`. With none of the first three, it uses
  `.branchy/branchy.sqlite3` in the current directory if that file exists;
  otherwise it exits with a usage error.
- **Tests:**
  - An autouse fixture gives every test its own working directory.
  - The memory store parameter is gone; the stores tested are SQLite and,
    with `BRANCHY_TEST_POSTGRES_DSN`, Postgres.
  - Postgres chat tests use the fixed `branchy` schema, which is dropped
    before and after each test.
  - The two-process test opens both chats with the same `postgres_url` (or
    none), as an app does.

### Verification Plan

- **Build:**
  - `uv build` produces a wheel and an sdist;
  - `uv sync` and `uv sync --extra postgres` both exit 0;
  - `uv run python -c "import branchy"` succeeds after each sync.
- **Tests:** `uv run pytest` passes after every step.
- **Syntax check:** `uv run python -m compileall src` succeeds. No linter is
  added.
- **Coverage:** each public method has at least one success-path test, and so
  does each store protocol method:
  - `route`, `record` and `add_message`;
  - the views;
  - the viewer entry points.

  Error-path tests cover:
  - ids, replay and duplicate mismatches;
  - conflicts and other store errors;
  - check timeout and error;
  - cancellation;
  - a second event loop;
  - schema versions;
  - the CLI arguments.
- **Accuracy (G9):**
  `uv run python eval/summary.py --check-baseline eval/baseline.json` exits 0.
- **Cost:** `uv run python tools/bench_calls.py` on 0.5.0. The result is
  recorded in the Performance NFR and compared with the cache trigger.
- **Postgres (G7):** the CI job passes the contract tests, the route/record
  tests and the two-process test.
- **Manual:**
  - run `examples/openai_sdk.py` with a real key;
  - run the README FastAPI example as three processes on one Postgres
    database (CUJ 5).
