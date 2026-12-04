# Consolidated Review Report: ADR 0005

**Target:** `decisions/0005-sdk-neutral-route-record-async-postgres.md` (1257 lines, Status: Proposed)
**Mode:** Consolidated report. Stages 5 to 9 ran without checkpoints.
**Ranges:** FeatureRange covers lines 1-735 and DetailedRange covers lines 736-1257. The boundary is the heading `## Detailed Implementation Plan`.

**Stage reports:**

| Stage | File | Reviewers |
|---|---|---|
| 5 | `zoom_out_report.md` | zoom-out, inventive catalyst |
| 6 | `comprehension_report.md` | comprehension (document only) |
| 7 | `critic_report.md` | design, structural, style |
| 8 | `intermediate_zoom_out_report.md` | zoom-out (audits stages 5-7) |
| 9 | `implementation_readiness_report.md` | implementation readiness, codebase details, style |

Every reviewer ran. None failed.

## Verdict

- **What holds:** the direction is sound. The route/record split, idempotency through the existing primary key, the "never re-route" conflict policy, SQLite by default with Postgres as an option, and async built on a shared I/O-free core all held up against the code. No reviewer reopened any of the author's decisions. No reviewer found a false compromise.
- **What is not ready:** the document is not ready to accept or implement. There are three kinds of problem:
  1. **The concurrency model has defects.** The tree cache and its per-conversation locks cause most of the design Majors. A simpler copy-on-write shape removes them (A-1).
  2. **The storage layer has correctness gaps.** These are mixed-version loads, the shared aiosqlite connection, and the async viewer.
  3. **The plan is not executable.** Steps are out of order, files are missing from the lists, behaviour is unspecified, and the same interfaces are described twice in ways that disagree.

## Priorities

- 🔴 **Blocker:** fix before the ADR can be accepted.
- 🟡 **Major:** fix before implementation starts.
- 🟢 **Nit:** clean up when convenient.

---

## 🔴 Blockers

### A-1. Replace the shared mutable tree cache and its locks with copy-on-write snapshots
- **Problem.** Today each conversation has one cached tree that calls change in place. A lock guards it, and that lock lives inside a cache entry that can be evicted. This causes several failures:
  - locks are lost when an entry is evicted;
  - `route()` holds the lock across the LLM check, which can take up to 10 s;
  - a cancellation during `record()` leaves the cache wrong (G5 breaks);
  - the cache dictionary itself is not thread-safe;
  - with `store=None`, eviction loses data.

  The design also ends up with two concurrency mechanisms, and only one of them works across processes. The source brief (`concepts_brief.md:85-86`) already said `record()` should "work on a copy".
- **Action.**
  - Cached trees become read-only snapshots, each stamped with its version.
  - `route()` takes no lock.
  - `record()` applies the turn to a copy, saves it with the version check, and puts it into the cache only after the save succeeds.
  - Delete §5 step 6 and the locks bullet in §7.
  - Add one paragraph to §7: "Correctness rests only on the store's version check; caches are performance only."
  - Add copy-on-write to the Alternatives.
  - Optional, for the author to decide: drop the cache altogether. In CUJ 6, most calls reload anyway.
- **Scope:** §5 (373-381), §7 (409-424), §8 (434), G5, Step 4.1 (878-879), Step 12.1 (1077).

### A-2. With `store=None`, never evict
- **Problem.** If there is no store, an evicted conversation is lost. Route and record have no rule for this case.
- **Action.**
  - Say that a memory-only chat never evicts, and that its memory is then unbounded.
  - `record` uses `tree.version` and never raises `StoreConflict`.
  - Add a test.
- **Scope:** §7, Step 4.1, Step 6.1.

### A-3. The `AsyncSQLiteStore` connection must serialise transactions
- **Problem.** Concurrent `save_turn` calls on one aiosqlite connection interleave their `BEGIN IMMEDIATE` statements, and the second one fails.
- **Action.**
  - Hold one `asyncio.Lock` in the store around each transaction and each load.
  - Run `ROLLBACK` on `BaseException`, then re-raise.
  - Add a contract test with two concurrent saves.
  - Do not add a connection pool.
- **Scope:** §8 (437), Step 11.2 (1058-1066), Step 13.1.

### A-4. `load()` must read inside one transaction
- **Problem.** `load()` reads `trees`, `nodes` and `stickers` as separate statements (`store.py:109-157`), and the Postgres design copies this under READ COMMITTED. A concurrent commit can produce a tree that never existed and a reused `created_seq`. The Turn's history is then built from that tree.
- **Action.**
  - SQLite: `BEGIN … COMMIT`.
  - Postgres: `REPEATABLE READ READ ONLY`.
  - Make this part of the store contract and add it to the contract tests.
- **Scope:** §4 step 2, §9 (450-456), Steps 5, 11 and 15.

### A-5. The async class needs a working viewer path
- **Problem.** `ViewerCore` and `asgi_app` call their providers synchronously (`viewer/core.py:114`, `viewer/asgi.py:9`). The async store's methods are coroutines.
- **Action.** Choose one approach and list the viewer files and tests that change:
  - an async `ViewerCore` path;
  - a sync store used only for viewing;
  - an executor.
- **Scope:** §10, Step 12.1 (1081).

### A-6. Alternatives must give concrete trade-offs and must not attribute rejections without a link
- **Problem.** Most rejections say "Rejected by author" or "Rejected by the X reviewer" and give no link. These three give no technical reason at all:
  - **K:** the only reason given is "a proper async API is wanted".
  - **P:** no reason is given.
  - **J:** no deciding Con is named.

  This fails the feature-spec standard's Alternatives Rule.
- **Action.**
  - Start each reason with the trade-off. For K: a wrapper holds one thread per call for up to 10 s, so throughput is roughly the pool size divided by 10 s while checks time out.
  - Link to the relevant `concepts_brief.md` section, or drop the attribution.
  - Remove reviewer jargon ("inventive lens", "zoom-out reviewer", "Goldfish").
- **Scope:** Alternatives (516-670), lines 155 and 713.

---

## 🟡 Major

### Document identity and structure

**B-1. Decide that this file is ADR 0005.**
- Drop Step 1.1 ("Create" this file) or change it to "finalize status".
- Replace the self-citations "ADR 0005 says so" with "this ADR" (lines 390, 501, 707).
- Add the statement that line 9 promises but never makes: what changes about explicit placement in ADR 0001.
- Add the statement that "thread" in ADRs 0001-0004 now reads as "topic".
- Add one line saying this ADR uses the feature-spec layout.

**B-2. Describe each interface once.**
- The `core.py` functions differ between the §2 diagram, Step 3.2 and Step 12.1. The differences are `plan_route`, `check_duplicate` and the `reapply` and `build_turn` arguments.
- §4-§7 are largely repeated in Steps 3-4. Because of this, Stage 7 flagged issues that the plan had already answered.
- Keep the interfaces in the Technical Plan. Steps should list their files and say "per §N".
- Cut the code-level details: the `topic_ids` local, `OrderedDict`, the `_NEW_CONVERSATION` string, the SQL "module constants" and the literal timeouts.

**B-3. Open Questions.**
- Every entry is already resolved or not adopted, and lines 163-165 say both "to be decided" and "resolved".
- Delete the section, or write "None". Keep deferred items only in Future Improvements.

**B-4. Risks.**
- Rename §13 to "Known limits and risks".
- Add rows for: running out of the 5 retries, the Postgres pool size, Postgres polling by the viewer, and the bound on the router memo.
- Promote "Additional Resources" and "Future Improvements" to `##`.

**B-5. Add a glossary of five lines or fewer.**
- Define: the action labels (NEW/CONTINUE/SWITCH/FORK), FIRM vs TENTATIVE, sticker, active topic, topic return and history-lost.
- Alternatively, link the relevant sections of ADR 0002 and 0004.
- Delete code-level names rather than define them.

### Goals and claims

**B-6. Narrow G3.**
- Replay works only after `record()` has succeeded. A retry before that point routes the message again and may call the LLM again.
- On replay the first recorded answer wins. Log `answer_matches` on `record.duplicate`.
- Do not change `record()`'s return type.

**B-7. Correct the timing.**
- State the LLM check as "typically ~1 s, at most 10 s (timeout)" (lines 73, 623, 692).
- Give the source of each figure: 48%, 94.0% vs 98.5%, 10-25 ms with the conversation size, and "about a third".
- Define the metric behind 48% (also line 997).

**B-8. Restate G7, and choose one executor rule for all of `core.py`.**
- Executor threads still hold the GIL, and `record()`'s CPU steps are not covered.
- Either run everything inline and say so, or use exactly one executor hop for the rules.
- G8 should say "several processes sharing one Postgres", not "any number".

**B-9. Fix the false claim that Option A forces full reloads.**
- Incremental loading is possible on the current schema. Write "we reload in full; incremental load is deferred".
- Do not add `load_since` now.

### Design gaps

**B-10. Bound the shared router's memo caches.**
- `_features` and `_bg_cache` (`router.py:199-220`) are never evicted.
- Bound them as LRU memos keyed by message id. This is safe because message content never changes.

**B-11. Validate `Turn` in `record()`.**
- The target must be `None` or an existing assistant node in `turn.thread_id`. Otherwise raise `ValueError`.
- Document `Turn` as trusted server-side state.

**B-12. Specify the explicit path.**
- §4 and §5 must say how `reply_to=` and `new_topic=` skip the rules and the LLM check, keep `decided_by="explicit"`, and how a stale explicit turn is re-applied.

**B-13. Specify the `BranchingChat` surface.**
- Views without `thread_id=`, `tree` and `last_reply` refer to the default conversation.
- `record` sets `last_decision` and `last_message_id`.
- Passing both `tree_id=` and `thread_id=` raises `TypeError`.
- Give the provider for `start_viewer` and `viewer_app` with and without a store.
- Keep the parameter name `user_message`.

**B-14. The viewer on Postgres.**
- Require `--thread` for `postgresql://`.
- A filtered viewer needs a filtered version provider and a `TreeViewer` argument.
- State the precedence: `--store` > `--db` > `BRANCHY_STORE`.

**B-15. Async protocol detection.**
- `isinstance(async_store, TreeStore)` is true.
- Dispatch on `inspect.iscoroutinefunction(store.load)` and raise `TypeError` on a mismatch.
- List the `store=` values that `AsyncBranchingChat` accepts and its full public API.

**B-16. The judge split must keep failure behaviour.**
- `prepare()` catches its own errors.
- Only `acomplete` is wrapped in the timeout.
- Pass the `TimeoutError` to `conclude(error=…)`.
- Reuse `JUDGE_TIMEOUT_S`.
- Define the `ReviewRequest` type.

**B-17. Specify Postgres.**
- The DDL, including the `routing` type and the seeding of `meta`.
- `psycopg.sql.Identifier` for the schema name.
- `pg_advisory_xact_lock` around the DDL, for instances that start at the same time.
- A `ValueError` when there is no `conninfo` and no `pool`.
- The pool sizes and lazy `open()`.

### Plan scope and ordering

**B-18. Limit the rename to the public surface.**
- Rename `tree_id`→`thread_id` and `RoutingDecision.thread_id/threads`→`topic_id/topics`, with aliases.
- Defer the internal renames: `TopicRouter`, `TopicScore`, the `RouterState` fields and the `text.py` parameters.
- This also removes the following problems:
  - the incomplete rename of `judge.py` (`judge.py:101-112,194`);
  - the missed `ThreadRouter` callers (`chat.py`, `eval/run.py`, `eval/summary.py`, `conftest.py`);
  - the `RouterState` compatibility path;
  - the alias mechanism for `ThreadRouter` and `ThreadScore`.
- If any internal rename is kept, list every file and give the alias mechanism: a subclass that warns in `__init__`, or a module `__getattr__`.

**B-19. Fix the step order.**
- Every step leaves `pytest` passing: move the test edits from 6.4 into Step 2.
- Drop `StoreConflict(duplicate=True)`, which is never reached. If it is kept, define its signature and move it before Step 4.
- Add each dependency (`aiosqlite`, `psycopg`) and run `uv lock` in the step that first imports it.
- Number the steps without a gap; there is currently no Step 9.

**B-20. Make the file lists complete.**
- Add `stores/sqlite.py` to Step 11, which extracts the SQL constants.
- Add `stores/sqlite_async.py` to Step 15.3 for the schema-version check.
- The async store copies the connection settings (`timeout=30`, WAL, `synchronous=NORMAL`, `foreign_keys=ON`).
- The viewer JSON adds `thread_id` alongside `tree_id`. `page.py` reads `thread_id || tree_id` and updates line 418.
- `ConversationTree.tree_id`, the snapshot key and the SQL columns stay `tree_id`.

**B-21. Define the eval baseline.**
- Put `--check-baseline` and `--write-baseline` in `eval/summary.py`, which already groups by set and has the `exact/loss/tent` columns.
- Skip the TopiOCQA sets.
- Define the JSON schema.
- Give the exact CI command, and update `eval/README.md`.

**B-22. Specify the tests.**
- **Step 0.2:** the interleaved test checks that the node counts, the versions and `load()` match `to_dict()`.
- **Step 6.1, add these cases:** explicit placement through route/record; stale with an unchanged action; a record failure that is not a conflict; `store=None`; stale shown in `explain()`; a duplicate `user_message_id`; an LLM override that changes `topic_id`.
- **Step 19.1:** the two-process mechanism and its assertions.
- **Contract tests:** the fixture that runs the sync and async stores through one set of tests.
- **Logging:** the format (`extra=` fields per event) and `caplog` tests.
- **Wording:** say "success-path / error-path test", not "passing / failing".

**B-23. Separate unrelated scope and dependencies.**
- Move the `TreeViewer.wait()` change (line 1177) to its own change.
- Make `aiosqlite` an `[async]` extra, or record that the cost is accepted.
- Retitle Step 5, which says "without behaviour change".
- "Clear error" must name the exception type and its text.

---

## 🟢 Nits

**N-1. Formatting and layout**
- The ASCII diagram border (279-280).
- List markers and horizontal rules are inconsistent, and line 13 needs a blank line before it.
- Heading names should follow the standard.
- Move "The proposed solution" out of The Problem.
- Give `add_message` its own subsection.
- Turn §5 item 7 into prose.

**N-2. Links and repetition**
- Make Additional Resources real links: relative links to the ADRs and the brief, URLs for the PEPs and the LangChain page.
- Soften the PEP 3156 citation.
- Say "no switch" once.

**N-3. Wording**
- Calibrate the vague qualifiers: "adds complexity", "widely used", "any model", "could soften", "becomes the main cost", "prove costly".
- Fix the hard-to-read sentences (53-54, 210-211, 474-476, 740, 834, 936-937, 1151).
- Remove "today's" and the references to earlier plans.
- Remove contractions.
- Replace "=" used in prose.
- Use one style for the "Proposed Changes" bullets.

**N-4. Undefined names**
- Delete the code-level names `thread_switch_evidence`, `_NEW_CONVERSATION`, `list_trees`, `snapshot_all` and `global_version`.
- Define "the three tables", "the no-authentication warning" and "one Postgres".

**N-5. Release table**
- Remove "replay tests" from the pre-0.5.0 row.
- Make "(done: …)" name the commit `0e43b7f`.

**N-6. Smaller design points**
- During the deprecation release, `decision.thread_id` means a topic and `turn.thread_id` means a conversation. Say so in the warning text and the CHANGELOG.
- G9: offline, the TENTATIVE check can stall until DNS times out.
- Idempotency: the id must belong to a user node, and "same prompt" means exact equality.
- Remove the duplicate `_tree_for` / `tree_for`.

**N-7. Plan details**
- ADR 0001 is amended through a blockquote, not the status line. ADR 0002 also uses `thread_leaf`.
- Name `top_keywords`.
- Extract `to_history` from `chat.py:219-225`.
- Raise the duplicate-id error before `seq` is incremented (`tree.py:32`).
- The `test_judge.py` entry and Step 7.2 change nothing.
- The example uses the `LLM_*` environment variables.
- README: add a 0005 row, the glossary row at line 97, `--check-baseline`, and the `--db` example.
- CHANGELOG: rename `[Unreleased]`, then the date, tag and publish workflow.
- Add `anyio` to the dev group explicitly.
- `FakeLLM` needs an async wrapper.
- `open_store` imports lazily and defines its URL forms.
- `user_version` and snapshot `schema` are independent.
- `--db` is no longer required.
- Update the docstring at `server.py:22-23`.
- Give the exact `explain()` and panel text.
- The coverage rule matches the tests that are listed.
- `compileall` is a syntax check.
- `uv sync` has pass criteria.
- `timeout` has a unit.

---

## Recommended order of work

1. Decide A-1: copy-on-write snapshots, or no cache. That choice changes §5, §7, §8, Step 4 and Step 12, and it settles several Majors.
2. Decide B-18: the scope of the rename. That changes Step 2 and settles B-19's test-ordering issue for most files.
3. Apply B-1 and B-2 (document identity, a single copy of each interface). Then apply the other fixes to that one copy.
4. Then fix A-2 to A-6 and the remaining Majors. Leave the Nits for last.

---

## Traceability Matrix

| Action | Stage 5 | Stage 6 | Stage 7 | Stage 8 | Stage 9 |
|---|---|---|---|---|---|
| A-1 copy-on-write cache | — | — | D-M1, D-M2, D-M5 | Headline, Major (concurrency model) | R-M8 |
| A-2 `store=None` | — | — | D-M7 | D-M7 adopt | R-B1, K-M9 |
| A-3 aiosqlite transactions | — | — | D-M3 | D-M3 adopt | R-B2 |
| A-4 load in one transaction | — | — | D-M4 | D-M4 adopt | R-M19 (part) |
| A-5 async viewer | — | — | — | — | R-B3 |
| A-6 Alternatives Rule / jargon | Z-10 | C-10 | S-B1, D-Alt, Y-M2, Y-N1 | S-B1 adopt | — |
| B-1 document identity | Z-1 | C-2, C-14 | S-N4, S-N9, Y-M5 | Nit (one decision) | R-N1, K-Nit2, K-Nit3, Y9-N11 |
| B-2 one copy of interfaces / altitude | Z-2, Z-4 | C-7 | — | Major (duplication) | R-M6, K-M7 |
| B-3 Open Questions | — | C-11 | S-M3, Y-M1 | adopt | — |
| B-4 Risks / headings | — | — | S-M1, S-M2 | simplify | — |
| B-5 glossary | — | C-3, C-4, C-9, C-12 | — | Z-4 vs C-12 resolution | — |
| B-6 G3 / replay answer | Z-7 | C-1 | D-M10, D-N2 | simplify D-M10 | — |
| B-7 timing and sources | — | C-9 | D-M2 (part), Y-M3 | adopt | Y9-M2 |
| B-8 G7 / G8 / executor | I-3 | — | D-M12, Y-M4, Y-N5 | one rule | R-M15 (part) |
| B-9 Option A reload claim | I-1 | — | — | defer I-1, fix claim | — |
| B-10 router memo bound | I-2 | — | D-M8 | adopt as memo | R-M8 (part) |
| B-11 validate Turn | — | — | D-M9 | adopt | — |
| B-12 explicit path | — | C-5 | — | adopt | R-M13 (part) |
| B-13 chat surface | Z-11 | — | D-M6, D-N1 | one sentence | R-M9, K-M8, K-M10 |
| B-14 viewer on Postgres | — | — | D-M11 | polling half | R-N10, K-Nit17, K-M14 (part) |
| B-15 async protocol detection | — | — | — | — | R-M14, R-M15 |
| B-16 judge split behaviour | — | — | — | — | K-M13, R-N6 |
| B-17 Postgres spec | — | — | — | — | R-M19 |
| B-18 rename scope | Z-3 | C-8 | D-N3 | Z-3 over C-8 | R-M2, R-M3, K-M1, K-M2, K-M3, K-Nit6 |
| B-19 step order / numbering | Z-8, Z-9 | C-6, C-13 | — | drop `duplicate` | R-M1, R-M7, R-M16, K-M5, K-M6, Y9-M5, Y9-M1 |
| B-20 file lists | — | — | — | — | R-M5, R-M17, K-M11, K-M12, K-M14 |
| B-21 eval baseline | — | — | — | — | R-M11, K-M4, K-Nit4 |
| B-22 tests | — | — | D-M3 (test) | — | R-M10, R-M12, R-M13, R-M18, R-M20, R-N13, Y9-M4 |
| B-23 scope / deps / wording | Z-5, Z-6 | — | — | — | Y9-M1, Y9-M3 |
| N-1 to N-7 | — | C-12, C-13 | S-N1–S-N8, Y-N2–Y-N6, D-N3, D-N4 | — | R-N3–R-N13, K-Nit3–K-Nit17, Y9-N1–Y9-N10 |
