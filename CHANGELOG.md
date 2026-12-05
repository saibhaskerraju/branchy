# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). While the version is below 1.0,
minor versions may contain breaking changes.

## [Unreleased]

## [0.6.0] - 2026-12-04

Conversations can now be stored in PostgreSQL, so several app instances on
different machines can share them
([design 0005](docs/designs/0005-async-route-record-postgres.md), §10).
This release also fixes nine bugs found by a stress test of the whole
library ([REPORT.md](REPORT.md)). Two inputs that 0.5.0 accepted are now
refused with `ValueError` (see Changed). Nothing else from 0.5.0 changes or
is removed.

### Added

- `BranchingChat(postgres_url="postgresql://...")` stores conversations in
  PostgreSQL, with the new extra `pip install "branchy-chat[postgres]"`
  (psycopg 3 and psycopg-pool). Without `postgres_url`, nothing changes:
  SQLite stays the default.
  - branchy creates its schema (`branchy`) and tables itself on first use,
    safely when several instances start together; nobody creates them by
    hand. A database written by a newer branchy is refused.
  - Saves lock only the thread being written: turns on different threads
    never wait for each other, and a turn that lost a race is re-applied by
    `record()` as with SQLite.
  - On Windows, psycopg cannot use asyncio's default ProactorEventLoop. The
    first database call raises a `RuntimeError` that says to run the app on a
    `SelectorEventLoop`.
- The viewer command takes `--store FILE_OR_URL` (`--db` stays as an alias and
  is no longer required). Without either it reads `BRANCHY_STORE`, then the
  app's `.branchy/branchy.sqlite3` in the current directory. `--thread ID`
  (repeatable) shows only some threads.

### Changed

- The viewer on Postgres needs a thread filter: `viewer_threads=`,
  `viewer_app(threads=...)` or `--thread`. Without one,
  `BranchingChat(viewer=True)` and `viewer_app()` raise `ValueError` and the
  viewer command exits with a usage error, so the viewer never loads every
  conversation of a shared database.
- `python -m branchy.viewer` prints the store with its password hidden.
- The viewer's ETag comes from the database (thread count, summed versions
  and latest save time), so every app instance gives the same ETag and a poll
  that lands on another instance behind a load balancer still gets
  `304 Not Modified`. The page sends one poll at a time and keeps the current
  tree when a request fails.
- An empty `thread_id` or `message_id` (`""`) raises `ValueError`. Before,
  `thread_id=""` silently used the default thread, so callers with an empty
  session id shared one conversation. Pass `None` (or nothing) for the
  default.
- A NUL character (`\x00`) in a prompt or answer raises `ValueError` on
  every store. Before, SQLite stored it and PostgreSQL failed with a
  `DataError`.

### Fixed

- `export_viewer_html()` wrote a page that showed nothing, for every thread.
- A message containing `<!--<script>` broke the exported page.
- An empty or whitespace-only message crashed `record()` with `IndexError`.
- The LLM check read a sentence such as "It is a new topic." as option A,
  and overrode the rules with it. Prose answers now keep the rules'
  placement, and bare letters ("B", "b", "**B**") are read as before.
- After PostgreSQL dropped idle connections (restart, failover, proxy
  timeout), the next call on each pooled connection failed. Connections are
  now checked when taken from the pool.
- Several processes opening a new SQLite file at the same moment could fail
  with "database is locked".
- `record()` got slow on long threads: 4.2 s per save at 5,000 turns, now
  about 0.46 s. The stored topic summaries are unchanged.

### Documentation

- README: a "Why branchy" section, and a Limitations section with measured
  routing accuracy, input rules, speed and LLM behaviour.

## [0.5.0] - 2026-12-04

The API is now async only and split into `route()` and `record()`, so any
agent SDK can use branchy's routed history before its own model runs
([ADR 0005](decisions/0005-async-route-record-postgres.md)). Routing results
are unchanged, and database files from 0.4.0 open as they are.

### Breaking changes

- **Every `BranchingChat` method is a coroutine.** Run your whole program in
  one `asyncio.run(main())`, and create the chat inside it: a chat object is
  bound to the event loop of its first call, and a call from another loop
  raises `RuntimeError`.

  ```python
  # 0.4.0
  with BranchingChat(model="gpt-4o-mini") as chat:
      chat.add_message("How do I build an index?")
      print(chat.last_reply, chat.describe())

  # 0.5.0
  async def main():
      async with BranchingChat(model="gpt-4o-mini") as chat:
          turn = await chat.add_message("How do I build an index?")
          print(turn.answer, await chat.describe(turn))

  asyncio.run(main())
  ```

- `add_message()` returns a `Turn` (the reply is `turn.answer`, the user
  message id is `turn.message_id`), where it returned the message id. Its first
  parameter is now `prompt` (was `user_message`).
- The constructor argument `tree_id=` is now `thread_id=`. It is only the
  default: every method takes `thread_id=`, so one object serves many
  conversations.
- `describe(turn)` and `explain(turn)` take a `Turn`, where they took an
  optional decision.
- Removed from `BranchingChat`: `tree`, `last_decision`, `last_message_id`,
  `last_reply`, `close()`, sync `with`, and `viewer_app(kind=)`. Use the
  returned `Turn`, `await chat.aclose()` or `async with`, and
  `viewer_app()` (ASGI only). To read a thread's tree:
  `ConversationTree.from_dict(await chat.store.load(thread_id))`.
- The `store=` option is removed. Conversations are always stored in SQLite,
  in `.branchy/branchy.sqlite3` under the working directory (the 0.4.0
  default); 0.6.0 adds `postgres_url=` for PostgreSQL. A file path,
  `store=None` (memory only) and your own `TreeStore` are no longer accepted,
  and `branchy.store`, `SQLiteStore` and `TreeStore` are no longer public.

  ```python
  # 0.4.0
  BranchingChat(model="...", store="data/chat.sqlite3")
  BranchingChat(model="...", store=None)
  # 0.5.0: start the app from the folder that should hold .branchy/
  BranchingChat(model="...")
  ```
- `RoutingDecision.thread_id` and `threads` are now `topic_id` and `topics`
  (a topic is a branch of the tree; a thread is now the whole conversation).
  Records stored by 0.4.0 still load.
- `LiteLLMClient.complete()` and `reply()` are now `acomplete()` and
  `areply()`. `RoutingJudge.review()` and its completion-function argument are
  removed: use `prepare()`, your own model call, then `conclude()`.
  `RoutingJudge.from_litellm()` returns a `(judge, acomplete)` pair.
- The viewer: `viewer.wsgi_app` and the threaded `TreeViewer` are removed.
  `TreeViewer` runs on asyncio (`await start()`, `await stop()`), and viewer
  providers are async callables. The node detail route is now
  `/api/node?thread=<thread_id>&id=<message_id>`.
- Message and thread ids must match `^[A-Za-z0-9._:-]{1,128}$`.

### Added

- `route(prompt, *, thread_id, message_id, reply_to, new_topic)` returns a
  `Turn` with the routed history (`turn.messages`) and writes nothing;
  `record(turn, final_answer)` saves it. `add_message()` is `route()`, the
  reply, then `record()`.
- `Turn`: a serialisable value (`thread_id`, `message_id`, `prompt`,
  `decision`, `history`, `messages`, `base_version`, `replayed`, `answer`) that
  another process can record.
- Safe retries: with a `message_id`, a turn that is already recorded is
  returned as stored, and nothing is written. The first recorded answer wins.
- `RoutingDecision.base_version`, `saved_version`, `stale` and
  `reclassified_from`, shown by `explain()` and in the viewer.
- SQLite runs on `aiosqlite`, with one write and one read connection, so
  viewer reads never wait on a save. The schema version is recorded in
  `PRAGMA user_version`; reads never write the file. The full path of the file
  is logged at start-up (`store.sqlite`, INFO).
- Viewer: `viewer_app(threads=...)` and `viewer_threads=` limit it to some
  threads; the page escapes every id and text, and shows stale rows.
- `memo_size=` (default 10,000 messages) bounds the router's per-message cache.
- Structured log events on the `branchy` logger (`route.decided`,
  `route.replayed`, `check.failed`, `record.saved`, `record.duplicate`,
  `record.stale`, `record.conflict_retry`, `record.gave_up`), with no message
  text.
- `examples/openai_sdk.py`, and a README section on using branchy with your own
  agent SDK.
- `eval/summary.py --check-baseline` (run in CI and by `make eval`) fails when
  any routing result changes; `tools/bench_calls.py` times the per-call work.

### Changed

- **Conflicts are re-applied, not re-routed.** When another turn was saved on
  the thread between `route()` and `record()`, branchy keeps the placement your
  model's history came from, recomputes only the action (for example
  `CONTINUE` becomes `FORK`), and marks the decision `stale`. It tries up to 5
  times, then raises `StoreConflict`; calling `record()` again with the same
  `Turn` is safe. 0.4.0 routed again and retried once.
- branchy keeps no conversation in memory: every call loads the thread from the
  store. Routing, parsing and other CPU work run in the event loop's executor.
- The standalone viewer starts only when a web server module (uvicorn,
  hypercorn, gunicorn, daphne, granian) is not loaded, under
  `viewer_policy="auto"`; a running event loop is no longer taken as a sign of
  a web server. A direct `await chat.start_viewer()` always starts it.

## [0.4.0] - 2026-11-21

### Breaking changes

- `BranchingChat` now requires `model`. The `responder=` argument,
  `branchy.echo_responder` and `branchy.LiteLLMResponder` are removed: the chat's
  model writes the replies and also checks uncertain placements.
  `add_message(..., assistant_message=...)` still accepts a reply you generated
  yourself.

### Added

- Uncertain (`TENTATIVE`) placements are checked by the chat's model before the
  reply is written; `FIRM` placements never call it. If the call fails or times
  out, the router's placement is kept
  ([ADR 0004](decisions/0004-llm-review-of-tentative-decisions.md)).
- `RoutingDecision.uncertainty` (`"band"`, `"reference"` or `"margin"`) says why a
  placement is TENTATIVE; `RoutingDecision.llm` records the model's review;
  `decided_by` can be `"llm"`.
- The viewer shows `llm agreed`, `llm override` and `llm failed` badges, and an
  "LLM review" panel.
- `eval/run.py --llm` measures routing with the model check (answers are cached
  for reproducible reruns), and the report breaks TENTATIVE errors down by kind.
- New evaluation scenarios: `eval/scenarios/live.json` and
  `eval/scenarios/reference-and-rare-term.json`.
- `LICENSE` (Apache-2.0) and `NOTICE`.
- New cue `AFFIRMATION` and scenario set `eval/scenarios/affirmation.json`
  (short answers to an assistant's question).
- TopiOCQA evaluation sets: `tools/build_topiocqa_eval.py` downloads TopiOCQA
  (pinned sha256) and writes `eval/scenarios-topiocqa/chains.json` and
  `interleaved.json`. They are git-ignored (CC BY-NC-SA 4.0) and run
  separately. Turns may list `accept` alternatives in the scenario format.
- `eval/summary.py` and `make check`: unit tests plus one accuracy table over
  every eval set. `make eval-llm` adds the LLM review.
- `docs/ideas/`: recorded, unscheduled ideas (trained cue classifier, typo
  tolerance, untested scenarios).

### Changed

- A reference such as "in that" can move to another topic only if that topic
  matches on its own (not only better than the current one).
- An uncertain match outside the current topic joins that topic when they share
  a rare word (such as "fastapi"), instead of starting a new topic.
- "want", "need", "understand", "learn" and "know" mark a message as a request,
  so short messages like "I want to understand docker" can start a new topic.

### Fixed

- Personal and place pronouns (*he, she, his, her, their, there, here*) and
  pointers (*former, latter, above, mentioned*) count as references, so
  "where was he born?" no longer starts a new topic.
- A message with a return cue ("the first one", "going back to") that matches no
  earlier words is no longer placed as a new topic.
- A short reply ("yes", "sure, go ahead", "the refund please") right after an
  assistant question continues that branch as FIRM, without an LLM review.
- Together, these routing fixes raise correct placements on TopiOCQA (one topic
  per conversation) from 85.9% to 95.8% and cut lost history from 15.4% to
  4.5%; the project set is unchanged (94.0%).
- Viewer: auto-refresh and the Refresh button now redraw the tree when it
  changes (previously only the first load was drawn).
- Viewer: a browser tab left open across an app restart no longer stays stale.
- Topic summaries are rebuilt in one pass: about 4 ms instead of about 210 ms
  per message at 120 messages.
- Viewer: polling an unchanged tree no longer reloads it from the database.
