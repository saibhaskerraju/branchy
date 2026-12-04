# Stage 5: Initial Zoom Out Review — ADR 0005

Target: `decisions/0005-sdk-neutral-route-record-async-postgres.md` (lines 1-1257)
Reviewers: `egm-zoom-out` (standard `zoom-out-standard`), `egm-inventive-catalyst` (Mode: REVIEW)
Context: `chat.py`, `store.py`, `tree.py`, `router/router.py`, `router/judge.py`, ADRs 0001 and 0004, `concepts_brief.md`

## Verdict

The objective, the root problem and the direction hold. The design reuses what already exists:

- the route/record split;
- idempotency through the existing `(tree_id, message_id)` primary key (`store.py:51`);
- the re-apply conflict policy;
- reuse of `_classify`, which `judge.py:189` already calls;
- the reload-on-failure pattern in `_add_and_persist`.

Author rulings are recorded together with the rejected objections. Nothing is presented as consensus.

No false compromise detected in the author-decided items (overlap handling, conflict policy, native async, schema kept, deferred review). The inventive reviewer did find two compromises the document takes on without need (I-1, I-2).

## Zoom-out findings (`egm-zoom-out`)

### Major

**Z-1. The document is filed as the ADR it plans to create.**
- Step 1.1 (lines 773-786) says to "Create" this same path "in the format of ADRs 0001-0004". Those ADRs use Context / Decision / Consequences; this file is a full design doc.
- Lines 390 and 707 cite "ADR 0005" from inside ADR 0005.
- Step 1.2 promises that ADR 0005 records that "thread" in 0001-0004 now reads as "topic". No such statement exists.
- Line 9 says the doc "amends ADR 0001 (explicit placement…)" but never says what changes.
- **Fix:** do one of two things:
  - keep this as a design doc in another location, and make Step 1.1 a short ADR distilled from it; or
  - drop Step 1.1 and add the missing amendment and vocabulary statements here.

**Z-2. The `core.py` interface is stated three ways.**
- The §2 diagram (277-281) lists `plan_route(...)` and `reapply(tree, turn)`.
- Step 3.2 (846-858) has no `plan_route`, takes `reapply(tree, turn, router)`, and adds `check_duplicate`.
- Step 12.1 calls the rules through `run_in_executor` and never mentions `plan_route`.
- This module is the one meant to guarantee that a behaviour change is made once.
- **Fix:** state its contract once, at interface level.

**Z-3. The rename goes beyond the need (Step 2, 797-835).**
- The need is only that public `thread_id` means the conversation.
- Step 2 also renames internal names: `RouterState.active_thread`/`thread_leaf`, `text.py` parameters, `ThreadRouter`→`TopicRouter`, `ThreadScore`→`TopicScore` and viewer labels.
- Each rename adds alias code, deprecation tests (6.3) and test churn (6.4), and callers gain nothing from them.
- **Fix:** limit 0.5.0 to the public surface (`tree_id`→`thread_id`, `RoutingDecision.thread_id/threads`) and defer the internal renames.

**Z-4. The level of detail drops to code level in the Technical Plan and the Implementation Plan.**
- Examples:
  - the local variable `topic_ids` at `tree.py:130` (259-261);
  - ten log event names with their levels (§11);
  - the `_NEW_CONVERSATION` string (835);
  - `OrderedDict` and `_tree_for` (878-879);
  - "module-level constants" for SQL (1063-1064);
  - `asyncio.wait_for(..., timeout=10)` (1040).
- The Implementation Plan repeats §4-§5 almost word for word (880-885). That gives two copies that can drift apart; Z-2 is an example.
- **Fix:** keep the interfaces and the data flow, and cut the code-level detail.

### Nit

- **Z-5. Line 1177:** replacing the `viewer._thread` join with `TreeViewer.wait()` is unrelated scope. Do it in a separate change.
- **Z-6. Lines 1128-1129:** `aiosqlite` becomes a required dependency even for sync-only users, which works against G9. Use an `[async]` extra, or record that the cost was accepted.
- **Z-7. G3 (104-106) overstates the guarantee.** It holds only once `record()` has succeeded. A retry between `route()` and `record()` routes again, and may call the model again and get a different answer. State this limit.
- **Z-8. Lines 909-911:** in SQLite the version check runs first, so the primary-key duplicate path is never reached. `StoreConflict.duplicate` is the one addition to the store contract while the doc says "neither protocol gains new methods". Justify it or drop it.
- **Z-9. Line 738:** step numbering jumps from 8 to 10.
- **Z-10. Alternative K (619-626):** the thread wrapper is rejected on preference alone. The chosen design costs four store classes, a split judge and an async protocol. Give a measured reason, such as threads held during the ~1 s check at N concurrent requests.
- **Z-11. Line 887 / Step 4.1:** both a private `_tree_for` and a public `tree_for` are introduced. One is enough.

## Inventive findings (`egm-inventive-catalyst`)

### Major

**I-1. "Keep the schema" is treated as if it forces full reloads.**
- Scope: §13 (507-510), NFR Performance (689-691), Future Improvements (724-727), §5 retry loop (376-379).
- The ADR says that with Option A, every reload reads the whole tree and every save rewrites every sticker row. The current schema does not force this, for three reasons:
  - `nodes` is insert-only and has `created_seq`;
  - the `trees` row holds `seq`;
  - writers are serialised by the version check.
- So `SELECT ... WHERE tree_id=? AND created_seq > ?` can bring a cached tree up to date without a migration. Stickers can be upserted (`ON CONFLICT (tree_id, root_id) DO UPDATE`).
- Today each `StoreConflict` triggers a full reload, so 5 retries can mean 5 full-tree reads.
- **Fix:** add an optional `load_since(thread_id, after_seq)` capability, detected with `hasattr`, with `load()` as the fallback. Merge only the new nodes into the cached tree, and use upserts for the sticker diff.
- **Costs:** there are two load paths to test, and an evicted tree falls back to a full load. The fix also relies on `seq` staying monotonic.

**I-2. One router is shared across all conversations, but only the tree cache is bounded.**
- Scope: §7 (409-416), §4.1, the cache NFR.
- `ThreadRouter._features` and `_bg_cache` are plain dicts that are never evicted (`router.py:199-200, 207-219`). They were safe with one router per conversation. Shared across every conversation, they grow without limit in a long-running worker. Evicting a tree from the LRU does not free its features.
- Executor threads also change these dicts concurrently. That is safe under the GIL for single-key writes, but the ADR neither states nor tests it.
- **Fix:**
  - Keep the read-only `RouterData` and config in the shared router.
  - Move the per-message feature cache into the LRU entry, as `(tree, lock, features)`.
  - Bound `_bg_cache`.
  - Add a test that memory stays bounded across many `thread_id`s.
- **Costs:** the router signatures change, and an evicted conversation recomputes its embeddings on next use.

### Nit

**I-3. G7 (116-118) overstates the effect of running routing in an executor.** The 10-25 ms of pure-Python routing still competes for the GIL with the event-loop thread. The loop is slowed, not freed. Either:
- restate G7 as "not held for more than the GIL switch interval"; or
- precompute message features at `record()`, so `route()` only scores.

### Checked and judged genuine or resolved

- Overlapping turns: the version check plus `stale` handles them.
- Conflict policy: keep the target and re-apply the label.
- Idempotency: uses the existing primary key, so no migration is needed.
- Storage: SQLite by default, Postgres optional.

## Reuse check

No reinvention found. The proposed `ReviewRequest` split maps onto the existing `options` / `prompt` / `complete` steps of `RoutingJudge.review()` (`judge.py:151-199`).
