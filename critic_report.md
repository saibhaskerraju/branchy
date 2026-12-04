# Stage 7: Critic Review of ADR 0005

- **Target:** `decisions/0005-sdk-neutral-route-record-async-postgres.md`, FeatureRange lines 1-735.
- **Reviewers:**
  - `egm-design` (standard: `feature-spec-standard`)
  - `egm-structural` (standard: `feature-spec-standard`)
  - `egm-style`
- **Mode:** a single pass, because the review runs uninterrupted.
- **Context files:** `chat.py`, `store.py`, `tree.py`, `router/router.py`, `router/judge.py`, ADRs 0001 and 0004, `concepts_brief.md`.

## Summary

| Reviewer | Blocker | Major | Nit |
|---|---|---|---|
| Design | 0 | 13 (M1-M12 plus the Alternatives Rule) | 4 |
| Structural | 1 | 3 | 9 |
| Style | 0 | 5 | 6 |

- None of the design findings reopens a decision the author has made. They are gaps or wrong claims inside the chosen design.
- The structural Blocker is the standard's Alternatives Rule: a rejection is credited to a person and no link is given. The design reviewer raised the same issue as a Major.

---

## Design (`egm-design`)

### Major

**D-M1. A per-conversation lock lives in a cache entry that can be evicted (lines 414-422).**
- Suppose a conversation is evicted while a call holds its lock. The next call creates a new entry with a new lock. Two calls then change the same conversation under different locks.
- **Fix:** do one of the following, and say which in the ADR:
  - keep the locks in a separate map keyed by `thread_id`, such as a reference-counted map or a `WeakValueDictionary`; or
  - never evict an entry while its lock is held or someone is waiting for it.

**D-M2. `route()` holds the lock across the LLM check (lines 338-359 against 418, 73).**
- The lock is taken at step 1 and released at step 6, after the check at step 5. The check can take up to the 10 s `JUDGE_TIMEOUT_S`.
- §7 says the lock is held only while a call reads or changes the tree in memory. That statement is false for `route()`.
- The ADR says "about 1 s" in lines 73, 623 and 692. That is the typical time. The worst case is 10 s.
- **Fix:**
  - Use the split into `prepare()` and `conclude()`: release the lock during the LLM call, then take it again for `conclude()`.
  - State that `base_version` is the version seen at `prepare()`.
  - Write the timing as "typically about 1 s, at most 10 s".

**D-M3. One shared `aiosqlite` connection breaks transactions under concurrency (lines 437, 292).**
- `save_turn` runs `BEGIN IMMEDIATE`, then several awaited statements, then `COMMIT`.
- Meanwhile another coroutine's statements can run inside that open transaction. If that coroutine starts its own `BEGIN`, it fails.
- **Fix:**
  - Serialise each whole transaction with an `asyncio.Lock`, or give each transaction its own connection from a small pool.
  - Add a concurrency test to the 0.6.0 store contract tests.

**D-M4. A load can mix data from two versions (lines 342-344, 363, 380-381, 450, 456).**
- `SQLiteStore.load` (`store.py:109-157`) reads `trees`, `nodes` and `stickers` as separate autocommit statements. The Postgres design copies this under READ COMMITTED.
- A commit that lands between those reads produces a tree that never existed:
  - `version` and `seq` come from version N, while the nodes come from N+1;
  - a later `add_message` can reuse a `created_seq` that is already taken.
- `Turn.history` and the routing decision are built from that mixed tree.
- **Fix:**
  - Require `load()` to run inside one read transaction: `BEGIN … COMMIT` in SQLite, `REPEATABLE READ READ ONLY` in Postgres.
  - Make this part of the store contract.

**D-M5. Cancellation in async `record()` can break G5 (lines 364-381, 434).**
- The tree in memory is changed before the awaited save.
- If the save is cancelled, the reload in the error path must itself be awaited. A second cancellation skips it.
- `aiosqlite` may also finish the commit on its own thread after the coroutine was cancelled.
- **Fix:**
  - On any `BaseException`, evict the conversation from the cache synchronously, with no await. Alternatively, apply the turn to a copy of the tree and swap the copy in only after the save succeeds.
  - Document what cancellation means: the turn may or may not be stored, and calling `record()` again with the same `Turn` is safe.

**D-M6. Many methods still assume a single tree (lines 407-424).**
- These all read `self.tree` (`chat.py:191-360`): `show_tree`, `show_subtree`, `describe`, `explain`, `message_id(label)`, `last_reply`, `export_viewer_html`, and the viewer providers when `store=None`.
- The ADR does not say what `self.tree` means once one object serves many conversations. G6 promises that existing code keeps working.
- **Fix:**
  - Add `thread_id=None` to each of these methods.
  - Make `self.tree` a deprecated property that returns the default conversation.
  - Define what `last_reply` resolves against.

**D-M7. With `store=None`, eviction loses data (lines 414-416).**
- With no store, an evicted conversation is gone for good, and the next call starts from an empty tree.
- **Fix:** do one of the following, and document the choice:
  - turn eviction off when `store=None`, and state that memory then has no bound; or
  - reject the combination of `cache_size`, `store=None` and more than one conversation.

**D-M8. The shared router's caches grow without limit (lines 412-413; `router.py:199-200`).**
- `_features` and `_bg_cache` are never evicted. The 256-tree LRU does not bound them.
- This is the same finding as Stage 5 I-2.
- **Fix:** do one of the following, and list it in the plan or under Known limits:
  - put an LRU limit on these caches; or
  - key them by `(thread_id, message_id)` and clear a conversation's entries when its tree is evicted.

**D-M9. `record()` trusts a `Turn` that may come from outside (lines 319-321, 361-381).**
- The `Turn` is serialisable and may pass through another process.
- `ConversationTree.add_message` (`tree.py:46-47`) silently creates an orphan node when it is given a parent id it does not know.
- A wrong or tampered `Turn` can therefore write into any `thread_id`.
- **Fix:**
  - Check that the target is either `None` or an assistant node that exists in `turn.thread_id`. Raise `ValueError` otherwise.
  - Document `Turn` as trusted server-side state.

**D-M10. A retry silently keeps the first answer (lines 192-200, 345-350, 365-367).**
- On a replayed `record()`, the second `final_answer` is dropped, but the user has already seen that second answer. The caller gets no signal that the stored answer differs.
- **Fix:**
  - Expose the stored answer on replay, or return a small result: `message_id`, `duplicate`, `answer_matches`.
  - Log answer mismatches.

**D-M11. The viewer reads the raw routing JSON and polls every conversation (lines 466-477, 253-257).**
- The page JavaScript reads `r.threads` directly (`viewer/page.py:345-348`). The alias that `RoutingDecision` accepts does not reach it, so G6 breaks for old records.
- **Fix for the alias:** read `topics || threads` and `topic_id || thread_id` in the JavaScript.
- Without `--thread`, the viewer does two things every 2 s:
  - polls `global_version`, which is `SUM(version)` over all trees;
  - calls `snapshot_all`, which fully loads every conversation.
- On production Postgres that is a full scan of the store on every refresh.
- **Fix for the polling:** require `--thread` (or paging) for `postgresql://` URLs, and list the polling cost in the NFRs.

**D-M12. Some async CPU work is unaccounted for, and G7 is asserted rather than shown (lines 117-118, 349-352, 513, 687-688).**
- The executor thread still holds the GIL, so the event loop is only interleaved with it, not freed.
- None of the following is assigned to the executor:
  - in `record()`: `derive_state`, `_classify` and `refresh_stickers`, which costs O(nodes × topics);
  - full reloads: `from_dict` and JSON parsing.
- The 10-25 ms figure has no conversation size attached.
- **Fix:**
  - Say which steps run in the executor.
  - Give the conversation size behind the 10-25 ms figure.
  - Restate G7 as a bounded stall per GIL switch interval.

**D-Alt. Alternatives Rule (lines 516-670).** The same issue as S-B1 below. For K, a measured reason would be: a wrapper holds one thread per call for up to 10 s; pools are 40 threads (anyio) or min(32, cpus+4) (asyncio); so throughput tops out at about pool size ÷ 10 s while checks are timing out.

### Nit

- **D-N1. Line 387:** the new `add_message` renames `user_message` to `prompt`. That breaks callers who pass `user_message=` by keyword, which contradicts G6. Keep the old name or accept it as an alias.
- **D-N2. Lines 345-350, 365-367:** idempotency needs two details:
  - the matching id must belong to a `user` node, and an id that belongs to an assistant node should raise;
  - "same prompt" should be defined. Is it an exact string match?
- **D-N3. Lines 166-169, 247-251:** during the deprecation release, `decision.thread_id` means a topic while `turn.thread_id` means a conversation. Say so in the warning text and in the CHANGELOG.
- **D-N4. Lines 122-123:** "works offline for routing" leaves out a cost. Offline, every TENTATIVE placement still tries LiteLLM, and a hung DNS lookup can stall it for up to 10 s.

---

## Structural (`egm-structural`)

### Blocker

**S-B1. Rejections are credited to people with no link (Alternatives Rule) (lines 525-670).**
- Most entries say "Rejected by author" or "Rejected by the X reviewer(s)" and link nothing.
- Three entries give no concrete trade-off at all:
  - **K:** "a proper async API is wanted".
  - **P:** no reason is given.
  - **J:** the reason does not name which Con decided it.
- **Fix:**
  - Start each reason with the concrete trade-off.
  - Then either drop the person credited, or link the `concepts_brief.md` section or the issue/PR where the decision was made.
- Alternative A, which cites commit `c3f7f84`, already passes.

### Major

**S-M1. There is no Risks & Mitigations section (lines 505-514, 674-707).**
- §13 "Known limits" is an H3 inside the Technical Plan and gives no mitigations.
- Nothing covers:
  - exhaustion of the Postgres pool;
  - running out of the 5 retry attempts under sustained contention;
  - the memory used by the LRU;
  - the risk from new dependencies;
  - the risk that splitting the judge changes sync behaviour.
- **Fix:** add `## Risks & Mitigations` after the Alternatives, as a table with the columns Risk | Impact | Mitigation | Residual. Fold §13 into it.

**S-M2. Heading levels (lines 711, 722).** "Additional Resources" and "Future Improvements" are H3s, so they sit under Non-Functional Requirements. Promote both to `##`.

**S-M3. Open Questions lists resolved items and repeats other sections (lines 151-174).**
- Every entry is already resolved or not adopted. The deferred review appears three times.
- The section also comes before the design it settles.
- **Fix:**
  - Delete the resolved entries, or rename the section "Decisions Taken During Review" and move it after the Alternatives.
  - Keep deferred items only under Future Improvements.

### Nit

- **S-N1. Lines 84-93:** "The proposed solution" sits inside `## The Problem`. Move it to the Overview.
- **S-N2. Lines 387-391:** `add_message` is described inside the `record()` subsection. Give it its own subsection.
- **S-N3. Line 382:** item 7 is a note, not a step. Make it a paragraph after the list.
- **S-N4. Lines 390-391, 501, 707:** the document cites itself as "ADR 0005". The same issue is raised as Z-1 and C-2.
- **S-N5. Lines 279-280:** the right border of the ASCII diagram is one column short.
- **S-N6. Lines 713-720:** the Additional Resources entries are not links. Link the ADRs and `concepts_brief.md` relatively, and give full URLs for the PEPs and the LangChain page.
- **S-N7. Formatting consistency:**
  - List markers are mixed (`- ` and `*   `). Use one.
  - Horizontal rules appear only in some places. Use them everywhere or nowhere.
  - Line 13 needs a blank line before it.
- **S-N8. Lines 41, 95/128, 243:** some headings differ from the names in the standard ("Problem Statement", "Goals & Non-Goals", "Proposed Architecture").
- **S-N9.** The template differs from ADRs 0001-0004, which use Context / Decision / Consequences. Add a line that says so.

---

## Style (`egm-style`)

### Major

**Y-M1. Open Questions are closed decisions, and one entry contradicts itself (lines 151-174).**
- Lines 163-165 say both "To be decided in the Technical Plan" and "Resolved by author".
- Same section as S-M3.

**Y-M2. Review-process jargon (lines 155, 558-559, 567-569, 575-576, 585-587, 597-598, 617, 670, 713).**
- Phrases such as "inventive lens", "zoom-out reviewer" and "Goldfish findings" mean nothing to a reader of the ADR.
- **Fix:** keep the technical reason and drop the attribution.
- Same issue as C-10.

**Y-M3. Numbers with no source, and a time bound that conflicts with the timeout.**
- "About 1 s" (lines 73-74, 623-624, 692) conflicts with the 10 s timeout at line 306.
- These figures cite no eval set, command or commit:
  - "48% topic-return" (line 159);
  - "94.0% vs 98.5%" (lines 556-557);
  - "10-25 ms" (lines 513-514, 687);
  - "about a third" (line 693).
- **Fix:** give the source of each figure once, and define "topic-return accuracy".

**Y-M4. Absolute wording in the goals (lines 116-121).**
- **G7:** only `route` runs in the executor, not `reapply`, `replay` or `build_turn`.
- **G8:** "any number of processes on any number of machines" ignores the size of the Postgres pool.
- **Fix:** state the actual limits.

**Y-M5. The document cites itself, and the behaviour change is stated three times (lines 219-221, 388-391, 706-707, 501).**
- **Fix:** state the behaviour change once, in §5, and refer to it from the other places.

### Nit

- **Y-N1. Lines 625-626:** "proper" is a judgement word. Replace it with the thread-cost reason.
- **Y-N2. Vague qualifiers:**
  - "adds complexity" (525-526)
  - "widely used" (634)
  - "any model" (660)
  - "could soften" (666)
  - "becomes the main cost" (726-727)
  - "if wrong routes prove costly" (732): name the trigger.
- **Y-N3. Lines 53-54, 210-211, 474-476:** these phrases are vague or hard to parse. Rewrite them with concrete outcomes.
- **Y-N4. Line 260-261:** this refers to an earlier plan the reader never saw. Line 500 says "(done: …)" but is unclear about what was done.
- **Y-N5. Lines 352, 720:** PEP 3156 defines `run_in_executor`, but it does not prescribe running CPU work in an executor. Soften the citation.
- **Y-N6.** The point "no switch for the LLM check" is repeated at lines 37-39, 138-139 and 555-558. Keep it in the Non-Goals and in Alternative D only.

---

## Cross-stage overlaps

| Finding here | Same issue as |
|---|---|
| D-M8 | Stage 5 I-2 |
| D-M12, Y-M4 (G7) | Stage 5 I-3 |
| D-M2 / Y-M3 (1 s against 10 s) | (new) |
| S-N4, Y-M5 | Stage 5 Z-1, Stage 6 C-2 |
| Y-M2 | Stage 6 C-10 |
| S-M3, Y-M1 | (new; partly Stage 6 C-11) |
| D-Alt, S-B1, Y-N1 | Stage 5 Z-10 |
