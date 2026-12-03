# SDK-Neutral Route/Record API for branchy

* **Author:** Bhasker Raju
* **Date:** 2026-12-03

> **Superseded in part.** The design document written from this brief (ADR
> 0005) records later author decisions that override this brief: native async
> on a shared core with `aiosqlite` (not a thin thread layer), a README Async
> section for `AsyncBranchingChat` (not `asyncio.to_thread`), short
> per-conversation locks, `last_decision`/`last_message_id` kept, and one chat
> object serving many conversations with `thread_id` passed per call.

## Overview

branchy (`branchy-chat`, version 0.4.0) stores a chat as a tree and, before
each reply, chooses which branch a new user message belongs to. Today one call,
`BranchingChat.add_message` (`src/branchy/chat.py:200`), does three things at
once: it routes the message, asks branchy's own LiteLLM model for a reply, and
saves both.

Agent SDKs (LangGraph, the OpenAI Agents SDK, the Anthropic SDK, plain HTTP
loops) run their own model, tools and retries. They need branchy as a
standalone component with a three-step loop:

1. **Route.** Give branchy the user's prompt. Get back the routing decision and
   the history of the chosen branch as plain `{"role", "content"}` dicts.
2. **Run.** The caller's SDK sends that history, plus the prompt and its own
   in-turn tool calls and tool results, to its own model.
3. **Record.** Give branchy the final answer the user saw. branchy stores only
   the prompt and that answer, with the routing decision made in step 1.

branchy never reads or writes the SDK's state or checkpointer, and the package
ships no SDK-specific code. Turning branchy off means the caller sends its own
full history again.

The target user is a developer who already has an agent built on some SDK and
wants each model call to receive only the relevant part of a long, mixed-topic
conversation. The value is fewer input tokens and less off-topic context per
call. The risk is the reverse: when branchy picks the wrong branch, the model
gets less useful context than a flat transcript would give it.

## Analysis

### Reviewer status

| Reviewer lens | Status |
| --- | --- |
| `egm-design` (Skeptical Architect) | completed |
| `egm-codebase-details` (Codebase Accuracy) | completed |
| `egm-zoom-out` (Contrarian / YAGNI) | completed |
| `egm-comprehension` (UX & Developer Ergonomics) | completed |
| `egm-implementation-readiness` (Migration, Operations & Readiness) | completed |
| `egm-structural` (Long-Term Maintenance & Structure) | completed |
| `egm-inventive-catalyst` (Inventive Catalyst) | completed |

### What the reviewers agree on

- **The route/record split is the right core change.** Every lens accepted
  it. Today a caller cannot get the routed history before the reply exists
  without calling the private `_sync()` and `_route()`.
  - `add_message(prompt, assistant_message=answer)` already routes and stores
    the full decision, but it routes only after the answer exists. By then the
    SDK has already sent some history, and this second routing may not match
    it.
  - `add_message(..., reply_to=...)` records the turn as
    `decided_by="explicit"` (`router.py:294-302`) and loses its scores.
- **Keeping SQLite as the default is right.** So is shipping no LangGraph or
  other SDK module.
- **On a write conflict, keep the chosen target; do not route again.** The
  answer was written from that branch's history, so routing again would store
  a decision that does not match what the model saw. The tree only grows, so
  the target still exists.

### Problems the reviewers found

**1. Bug in the current code (codebase, confirmed and fixed).** Status: fixed on
branch `add-langgraph`. `_add_and_persist` now reloads the stored tree before
re-raising any save failure, with a regression test
(`test_failed_save_leaves_no_unsaved_turn_in_memory`). Original finding:
`ConversationTree.add_message` increases the
in-memory `tree.version` (`tree.py:65`) before `_save` runs (`chat.py:268-272`).
If the retry after a `StoreConflict` also conflicts (`chat.py:282`), the unsaved
turn stays in memory. `_sync` compares only version numbers (`chat.py:254`), so
once the store reaches the same number the instance never reloads, and it
routes against a turn that was never stored. `record()` would inherit this. It
must change the in-memory tree only after the save succeeds, or work on a copy.

**2. A re-applied turn can carry a wrong label (design, codebase, readiness,
inventive).** With route/record, the gap between routing and saving is the
whole agent run, which can last seconds or minutes. If another writer continues the same reply in
that time, our turn becomes a fork, but its stored `action` still says
`CONTINUE`. ADR 0001 says forks hide context, and the README reports only
36-41% of automatic forks were acceptable. Fix: keep the target, recompute
`action` with the router's `_classify` (`router.py:235`) on the reloaded tree,
and store the original action as `reclassified_from`. Because nothing is routed
again, the retry can loop instead of stopping after one attempt. This changes
behaviour that the README documents (`README.md:227`), so it needs a CHANGELOG
entry.

**3. Overlapping turns on one conversation are the real race, and no database
fixes it (design, zoom-out, inventive).** The author's concern was that SQLite
will have race conditions. The current store is already safe for its own writes:
`BEGIN IMMEDIATE` plus a version check (`store.py:167`). The race that remains
is different. Two prompts on the same conversation routed from the same
starting version each build a history without the other's prompt. Postgres
does not change this. Fix: `Turn` records `base_version`, `record()` marks the
turn `stale` when the base moved, and the routing record stores both versions
so the gap can be measured. Document that branchy expects one turn at a time
per conversation.

**4. An off switch for the LLM check contradicts ADR 0004 and the success goal
(zoom-out, comprehension, inventive, structural).** ADR 0004 says "There is no
switch" and "No offline mode"; the check raises accuracy on the project set
from 94.0% to 98.5%. The author's success measure is that the right branch is
picked, so a rules-only mode works against it. What blocks SDK users is not the
check itself but that it must run through branchy's own LiteLLM model.
`RoutingJudge` already accepts any `complete(messages) -> str` function
(`judge.py:27, 61-74`). Proposal: the check stays required, and the caller
chooses who runs it:
  - a LiteLLM model string (the default, as today), or
  - their own completion function (sync, and async later).

If neither is given, branchy raises a clear error. This amends ADR 0004
instead of reversing it, through a new ADR 0005.

**Author decision:** no switch of any kind. The rules decide first; the LLM
check runs only on TENTATIVE placements, through the LiteLLM model, as
ADR 0004 already specifies. This is the current behaviour
(`RoutingJudge.should_review`, `judge.py`), so the first release keeps it as
is and ADR 0004 is not amended on this point. Over the test sets about a third
of messages are TENTATIVE (31% project set, 35-37% TopiOCQA). A
caller-supplied `complete=` function is deferred: it can be added later
without changing this rule.
- **Name the function `complete=`, not `judge`.** It is a text-completion
  function; a `RoutingJudge` class already exists under the other name.
- **Document its contract:** it receives a system message plus a user message,
  and must return text that contains an option letter.
- **Enforce the 10 s timeout in branchy.** Today the limit is passed to
  LiteLLM (`chat.py:90`), so a user function would get no timeout. On a
  timeout or error, keep the rules' placement and record the error, as today.

**5. Idempotency without a schema change (zoom-out; others asked for exact
rules).** SDKs retry and replay steps. The `nodes` table already has the
primary key `(tree_id, message_id)` (`store.py:51`). If the caller can supply
the user message id, or `route()` assigns one into the `Turn`, then a second
`record()` with the same id hits that key. Rules:
  - The id is unique per conversation (`tree_id`).
  - Recording the same id again returns the existing id and changes nothing.
  - The same id with a different prompt raises an error.
  - `route()` must also accept the id. If that turn is already stored, it
    returns the stored decision and history instead of routing again.
    Otherwise a replayed step would see its own earlier answer as history
    (readiness).

This avoids a new `external_id` column, and so avoids a migration in the first
release.

**6. `Turn` must be plain data (structural, comprehension, readiness).** SDKs
can route in one process and record in another, for example a LangGraph run
resumed on another worker. `Turn` is a serialisable pydantic model holding:
  - `tree_id`, `prompt` and the user message id;
  - the `RoutingDecision` and `base_version`;
  - `history` (without the prompt) and `messages` (history plus the prompt).

It holds no reference to the chat instance. `last_decision` and
`last_message_id` (`chat.py:93-94`) are per-instance and wrong under
concurrent use, so the `Turn` replaces them for this API. A `Turn` that is
never recorded leaves nothing behind. `route()` also takes `reply_to=` and
`new_topic=` so explicit placement still works.

**7. Tests and CI must come first (all lenses).** The repo has release and
publish workflows but no workflow that runs the tests on a push. No test
covers `StoreConflict` or concurrent writers. Before the refactor, add:
  - a pytest CI workflow;
  - a conflict test and a replay test;
  - an `eval/run.py` rules-only accuracy check, which needs no network.

The fake LLM patches `litellm.completion` (`tests/conftest.py:84-89`), so a
user-supplied completion function needs new fixtures.

**8. Name collision: "thread" (comprehension).** branchy's routing output calls
a topic a `thread` (`thread_id`), while LangGraph and OpenAI use "thread" for the
whole conversation, which branchy calls `tree_id`. The README needs a mapping
table (SDK conversation or thread id → `tree_id`). **Author decision (made
during drafting):** branchy adopts the SDK meaning. `thread_id` is the whole
conversation (today's `tree_id`), and `topic_id`/`topics` name a topic inside
it (today's `RoutingDecision.thread_id`/`threads`), with deprecated aliases for
one release and no database migration.

**9. Logging is almost absent (readiness, codebase).** There are two
`logger.info` calls. Add named log events for route, completion-function call
(latency and outcome), conflict and retry, duplicate id, and stale turn. Include
`tree_id`, message id and versions. Log no message content by default.

### Disputed: async and Postgres

**Author decision on Postgres:** in scope. The target deployment is a FastAPI
app on a cloud platform with autoscaling. Each instance has its own disk, so a
SQLite file per instance splits one conversation across several files, and
SQLite on a network filesystem risks corruption. A central Postgres gives every
instance the same tree, and branchy's version check already handles two
instances writing to one conversation. This is the multi-machine deployment
the reviewers named as the condition for bundling a Postgres store. SQLite
stays the default. Because FastAPI is async, async support moves up in
priority too. The reviewer positions below are kept for the record.

- **Postgres.** Three lenses (design, zoom-out, inventive) recommend not
  bundling a `PostgresStore`:
  - It does not help pick the right branch.
  - It does not fix the race in problem 3.
  - The `TreeStore` protocol is already public.

  Their alternative: publish the store contract tests so anyone can write a
  Postgres store against the protocol, and add a bundled one when a real
  deployment across several machines needs it. Structural and readiness accept
  Postgres only as a later, separate release, and list what it would need:
  - one shared SQL text per dialect;
  - a migration baseline;
  - viewer filtering by tree, since the viewer has no authentication and would
    otherwise show every tenant's conversations;
  - a protocol change that does not break existing third-party stores (the
    protocol is `runtime_checkable`, which checks only method names).
- **Async.** Zoom-out recommends deferring it. Routing takes 10-25 ms of CPU,
  the store is local, and only the completion call is slow, so
  `await asyncio.to_thread(chat.route, prompt)` covers it. Structural accepts
  async as its own release after route/record.

  If built, the reviewers agree on four points:
  - Async SQLite runs on one dedicated worker thread, not a thread pool.
    `SQLiteStore` keeps one connection per thread and `close()` closes only
    the caller's (`store.py:71-82, 239-243`).
  - The judge must be split into prompt building and answer parsing, so the
    sync and async classes each make the call themselves.
  - Routing CPU work runs off the event loop.
  - A per-conversation asyncio lock is dropped: it cannot span the
    route-to-record gap and does nothing across processes.

### Secondary trade-offs and costs

- **Cost of each turn grows with conversation size.** It grows with the number
  of messages in the tree, not with the number of turns per second:
  - `_sync` reloads the whole tree whenever the version moves;
  - `derive_state` sorts every node;
  - every save deletes and rewrites all sticker rows (`store.py:213-219`),
    although only the viewer uses stickers;
  - `global_version` sums over all trees on every viewer poll.

  This is fine at the README's tested size (up to 120 messages) but matters
  for multi-server use, so it weakens the case for Postgres before an
  incremental load exists.
- **LiteLLM is a required dependency** (`pyproject.toml:15`) of a package that
  calls itself SDK-neutral. The structural lens suggests recording now, in
  ADR 0005, the intent to move it to a `branchy-chat[litellm]` extra in a
  later breaking release.
- **Two schema numbers already exist in name.** The snapshot `"schema": 1`
  (`tree.py:157,168`, `store.py:150`) is separate from any future database
  schema version (for example `PRAGMA user_version`). Keep them independent,
  and test that a 0.4 process can still open a database a newer version has
  touched.

### Inventive resolutions (inventive catalyst)

- **Deferred review instead of an off switch.** If no completion function is
  given, `route()` could return a TENTATIVE `Turn` with its closed list of
  options. The caller then either resolves it with their own model
  (`turn.resolve(letter)`) or accepts the rules' choice. The stored decision
  records `review: "deferred" | "skipped"`, so evaluation can tell the cases
  apart. This keeps branchy model-free while keeping the check in the loop. Its
  cost is a larger API.
- **Cushion for wrong routes.** For TENTATIVE turns only, the `Turn` exposes
  the runner-up branch's latest exchange (clipped), which the caller may
  include. This is aimed at the 48% topic-return accuracy. It costs tokens and
  needs a new evaluation metric.
- **Append-only turn log as the store.** Store one row per turn keyed by
  `(tree_id, turn_no)` with a unique message id, and rebuild stickers and the
  active topic on load (ADR 0001 already says state is derived, not stored).
  Then:
  - concurrency and idempotency come from two unique constraints instead of a
    read-check-write transaction;
  - the store protocol shrinks to `load_since` and `append`;
  - async becomes one generic thread adapter;
  - a Postgres port becomes small.

  Its cost is a schema migration from 0.4.

### Ideal Final Result

branchy is a deterministic function from (conversation snapshot, prompt) to a
`Turn`, plus an append-only store whose unique keys provide concurrency and
idempotency. The routing check runs on whatever model the caller owns. Async is
a thin adapter over the same code. Nothing framework-specific ships, and the
store holds only prompts, final answers and routing decisions.

## Goals vs. Non-Goals

* **In-Scope Goals:**
  - A public `route()` that reloads the conversation if another process wrote
    to it and runs rules plus the routing check. It saves nothing and returns
    a serialisable `Turn` with `history` and `messages` as plain role/content
    dicts. It accepts `reply_to=`, `new_topic=` and a caller-supplied message
    id.
  - A public `record(turn, final_answer)` that:
    - saves the turn with its full routing decision;
    - on conflict, keeps the target and recomputes the action;
    - is safe to repeat for the same message id;
    - leaves the in-memory tree unchanged unless the save succeeds.
  - `add_message` kept as a shortcut built on `route()` and `record()`.
  - Routing unchanged: rules first, LLM check through LiteLLM only on
    TENTATIVE placements, no switch.
  - The phantom-node bug fixed (done).
  - An optional `PostgresStore` (sync, then async) for autoscaled deployments,
    installed with an extra; SQLite stays the default.
  - ADR 0005, which records the route/record API, the conflict policy, the
    change to ADR 0001's notes on explicit placement, and the Postgres store.
  - A pytest CI workflow plus conflict, replay and rules-only accuracy tests,
    added before the refactor.
  - Structured logging of routing, checks, conflicts, duplicates and stale
    turns, without message content.
  - A README section, "Using branchy with your own agent SDK", covering:
    - the three-step loop;
    - a mapping table from SDK thread id to `tree_id`;
    - the known accuracy limits;
    - `asyncio.to_thread` for async callers.
* **Out-of-Scope Non-Goals:**
  - Any SDK-specific module, middleware or optional extra (LangGraph or other).
  - Storing tool calls, intermediate model messages or system prompts.
  - Reading or writing an SDK's state or checkpointer.
  - Any switch that turns the routing check on or off.
  - A native async API in the first release.
  - A caller-supplied completion function for the routing check, delete APIs,
    non-text content, and making LiteLLM optional (all deferred).

## Alternatives Weighed

- **A LangGraph integration module or middleware shipped in the package.**
  Rejected by author: LangGraph API changes would force branchy releases, and
  it adds complexity. A `langgraph` optional extra was added and then removed
  (commit c3f7f84).
- **Replacing SQLite with Postgres outright.** Rejected by author: it removes
  the offline, zero-setup installation.
- **Documentation-only glue over today's public API.** Rejected by author:
  turns placed with `reply_to=` are recorded as `decided_by="explicit"` and
  lose their routing explanation, and getting history before the reply exists
  needs the private `_sync()` and `_route()`.
- **A rules-only mode (`model=None`) for the routing check.** Rejected by the
  zoom-out, comprehension and inventive lenses: it reverses ADR 0004 and
  brings back known TENTATIVE errors (94.0% instead of 98.5% on the project
  set), which works against the success goal. Replaced by a required,
  caller-supplied completion function.
- **Routing again after a write conflict (today's behaviour).** Rejected by
  the design, codebase and readiness lenses for route/record: the stored
  decision would not match the history the model was given.
- **A new `external_id` column for idempotency.** Rejected by the zoom-out
  lens for the first release: the existing primary key `(tree_id, message_id)`
  gives the same guarantee if the caller can supply the message id, and it
  avoids a migration.
- **A per-conversation asyncio lock.** Rejected by the design and inventive
  lenses: it cannot cover the route-to-record gap and does nothing across
  processes. The version check is the real guard.
- **Contract tests only, no bundled `PostgresStore`.** Recommended by the
  design, zoom-out and inventive lenses until a real deployment across several
  machines exists. Rejected by author: the target is autoscaled FastAPI
  deployments, where instances cannot share a SQLite file.

## Key Decisions & Staging for Next Steps

**Decisions carried forward**

1. route/record split with a serialisable `Turn`; `add_message` becomes a
   shortcut on top.
2. On conflict, keep the target, recompute the action, and retry in a loop;
   never route again.
3. Routing is unchanged: rules first, the LiteLLM check only on TENTATIVE
   placements, no switch (ADR 0004 stands).
4. Idempotency through a caller-supplied user message id on the existing
   primary key, honoured by both `route()` and `record()`.
5. SQLite stays the default store; an optional `PostgresStore` serves
   autoscaled deployments; no SDK-specific code ships.
6. Releases are numbered from 0.5.0 (the package is at 0.4.0).
7. The phantom-node bug is fixed ahead of the redesign.

**Open decisions for the author**

- Whether to adopt the deferred-review option (`turn.resolve`) and the
  runner-up cushion.
- Whether to build the append-only turn-log store before Postgres, so the
  Postgres store is a small port of it.

**Proposed staging**

1. **Before any refactor:** add pytest CI and tests for conflict, replay and
   rules-only accuracy. The phantom-node bug fix is done.
2. **0.5.0:**
   - route/record and `Turn`;
   - re-apply conflict policy, and idempotency through message id;
   - ADR 0005, logging, the README SDK section, and one plain OpenAI SDK
     example.
3. **0.6.0:** async, as a thin layer with one dedicated SQLite thread, plus
   the store contract tests over sync and async.
4. **0.7.0:** `PostgresStore` (sync and async, `branchy-chat[postgres]`), a
   schema-version baseline, viewer `--store` taking a path or a
   `postgresql://` URL, and viewer filtering by tree.
5. **Later, on demand:**
   - incremental load or the append-only store;
   - a caller-supplied completion function for the routing check;
   - LiteLLM as an optional extra;
   - a delete API.

Next step after the author approves this brief: run `/egm:egm-draft` to turn it
into ADR 0005.
