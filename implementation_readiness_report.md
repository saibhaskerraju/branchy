# Stage 9: Implementation Readiness Test — ADR 0005

**Target:** `decisions/0005-sdk-neutral-route-record-async-postgres.md`, DetailedRange lines 736-1257.

**Reviewers and standards:**
- `egm-implementation-readiness` and `egm-codebase-details`, both against the `implementation-readiness-standard`.
- `egm-style`, against no separate standard.

**Mode:** single pass, run uninterrupted.

**Verdict: not ready.** Several steps still leave a design decision to whoever implements them. Some steps run in an order that leaves the build or the tests broken partway through a release. The codebase reviewer confirmed that most of the code references are accurate (see the end of this report).

Readiness and codebase found several issues independently. Those are merged below, with both source IDs given (R- for readiness, K- for codebase).

| Reviewer | Blocker | Major | Nit |
|---|---|---|---|
| Readiness (R) | 3 | 20 | 13 |
| Codebase (K) | 0 | 14 | 17 |
| Style (Y9) | 0 | 5 | 11 |

---

## Blockers

**IR-B1. A tree cache with `store=None` loses conversations, and route/record have no rule for this case (R-B1, K-M9).**
- **Lines:** 878-879, 945. **Code:** `chat.py:64-65`, `chat.py:85`.
- **Problem:** When there is no store, an evicted conversation is gone for good. The plan also never says what `base_version`, the version check or retries mean without a store.
- **Fix:**
  - With `store=None`, never evict.
  - `record` uses `tree.version` and never raises `StoreConflict`.
  - Add a test for this case in 6.1.

**IR-B2. One shared `aiosqlite` connection breaks concurrent transactions (R-B2).**
- **Lines:** 1058-1066.
- **Problem:** When two `save_turn` calls overlap, both send `BEGIN IMMEDIATE` on the same connection, and the second fails. A cancellation can also leave a transaction open.
- **Fix:**
  - Guard each transaction with an `asyncio.Lock`.
  - Run `ROLLBACK` from `except BaseException`, then re-raise.
  - Add a contract test with two concurrent saves on different conversations.
- **See also:** Stage 7 D-M3.

**IR-B3. `viewer_app()` on the async class has no working provider (R-B3).**
- **Line:** 1081. **Code:** `viewer/core.py:114`, `viewer/asgi.py:9`.
- **Problem:** The viewer calls the snapshot and version providers synchronously, but the async store's methods are coroutines.
- **Fix:** Choose one approach and list the viewer files and tests it changes. Options:
  - an async path in `ViewerCore`;
  - a sync store used for viewing;
  - `run_in_executor`.

---

## Major

### Step order and dependencies

**IR-M1. Step 2 breaks the tests until Step 6.4 (R-M1).**
- **Lines:** 795-813 vs 957-963. **Code:** `tests/test_router.py:171-175`.
- **Fix:** Move the test edits into Step 2, and require `pytest` to pass at the end of every step.

**IR-M2. Step 4 depends on `StoreConflict(duplicate=True)`, which Step 5 adds, and that signature is never defined (R-M7, K-M5, K-M6).**
- **Code:** `store.py:11-12`.
- **Fix:**
  - Run Step 5 before Step 4, or merge the two.
  - Define `StoreConflict(msg, *, duplicate=False)`, and map `IntegrityError` to it.
  - Stage 8 recommends dropping `duplicate` entirely. If you drop it, this ordering problem goes away too.

**IR-M3. Dependencies are added after the steps that use them (R-M16).**
- **Lines:** 1058, 1128.
- **Problem:** `aiosqlite` is used in Steps 11-13 but added in Step 14. `psycopg` is used in Step 15 but added in Step 17.
- **Fix:** Add each dependency, and run `uv lock`, in the step that first imports it.

### Missed files and renames

**IR-M4. The judge.py rename is incomplete (R-M2, K-M1).**
- **Code:** `judge.py:24,97,101-112,156,194`.
- **Problem:** `options()` reads `decision.threads`, `state.thread_leaf` (5 times) and `state.active_thread`, and type hints use `ThreadRouter`. `model_copy(update={"thread_id": ...})` skips validation, so a missed rename silently keeps the rules' topic.
- **Fix:** List every rename in the judge. Add a test that an LLM override changes `topic_id`.

**IR-M5. Several callers that build `ThreadRouter` are not listed (R-M2, K-M3).**
- **Code:** `chat.py:18,87`, `eval/run.py:41,74,177`, `eval/summary.py:24,52`, `tests/conftest.py`.
- **Problem:** After Step 2 these callers emit deprecation warnings, including the CI baseline run.
- **Fix:** Add these files to Step 2.
- **See also:** Stage 8 recommends deferring the internal renames, which removes IR-M4 to IR-M7.

**IR-M6. `RouterState` is exported, but its field rename has no compatibility path (K-M2).**
- **Code:** `router/__init__.py:8,22`.
- **Fix:** Add deprecated properties, listed in 6.3 and 7.4, or record the rename as a breaking change.

**IR-M7. The deprecation-alias mechanism is not specified (R-M3, K-Nit6).**
- **Problem:** A plain alias cannot warn when it is constructed. `ThreadScore` has neither an alias nor a warning, and it is exported from `branchy.router`, not from the top-level package.
- **Fix:** Use a subclass whose `__init__` warns, or a module-level `__getattr__`, and add tests for it.

**IR-M8. The viewer JSON key change is ambiguous and would break the page (R-M5, K-M11).**
- **Lines:** 827-835. **Code:** `page.py:183,227,234,418,450`, `core.py:19,87`, `tree.py:158`.
- **Fix:** Add `thread_id` alongside `tree_id`, have `page.py` read `thread_id || tree_id`, and change the hard-coded new-conversation text at `page.py:418`.

**IR-M9. No decision on `ConversationTree.tree_id`, the snapshot key or the SQL columns (K-M12).**
- **Code:** `tree.py:12-13,158,170`, `store.py:35`.
- **Fix:** State that they stay `tree_id` internally.

**IR-M10. `sqlite.py` and `sqlite_async.py` are missing from the step file lists (R-M17, K-M14).**
- **Problem:** The "shared SQL constants" need edits to `sqlite.py` in Step 11, but today the SQL is inline (`store.py:92-230`). Step 15.3 leaves out `sqlite_async.py`, so the async store skips the schema-version check. The async store must also copy `timeout=30`, WAL, `synchronous=NORMAL` and `foreign_keys=ON` (`store.py:77-80`).
- **Fix:** Add both files to the relevant steps, and list the connection settings the async store must copy.

### Unspecified behaviour

**IR-M11. New fields on `RoutingDecision` have no types or defaults, and `saved_version` is undefined (R-M4).**
- **Lines:** 812-813.
- **Fix:** Spell out each field's type and default, and define `saved_version`.

**IR-M12. The `core.py` function list in Step 3.2 disagrees with the §2 diagram, and it is unclear whether `check_duplicate` raises (R-M6, K-M7).**
- **See also:** Stage 5 Z-2.

**IR-M13. The surface of `BranchingChat` is incomplete (R-M9, K-M8).**
- **Problem:** The plan does not say:
  - whether `route` or `record` sets `last_decision` and `last_message_id`;
  - which conversation `last_reply`, `show_subtree` and `export_viewer_html` refer to;
  - what happens when both `tree_id=` and `thread_id=` are passed;
  - which version provider to use with no store.

  It also needs to say that the four direct `self.tree =` assignments (`chat.py:73,85,257,296`) and the private helpers are removed.
- **Fix:** List every member with its new behaviour.
- **See also:** Stage 8 suggests one sentence: views without `thread_id=` use the default conversation.

**IR-M14. The `start_viewer` provider is described as different from today (K-M10).**
- **Code:** `chat.py:104-107`.
- **Problem:** Today, with a store, `start_viewer` already serves `store.snapshot_all`.
- **Fix:** State the provider explicitly for both modes.

**IR-M15. The cache and its locks are not thread-safe (R-M8).**
- **Problem:** No lock guards the `OrderedDict`, and an entry can be evicted while its lock is held. The shared router's `_features` also grows without limit.
- **Fix:** Stage 8's copy-on-write design removes the per-conversation locks. Bound the router memo either way.
- **See also:** Stage 7 D-M1 and D-M8.

**IR-M16. The logging mechanism is not specified (R-M10).**
- **Problem:** The plan does not say whether fields go in `extra=` or in the message, or which fields each event carries. There are no `caplog` tests.

**IR-M17. Async protocol detection and the async constructor are not specified (R-M14, R-M15).**
- **Problem:** `isinstance(async_store, TreeStore)` returns `True`, because both protocols are `runtime_checkable` and share method names. The `store=` values that `AsyncBranchingChat` accepts are not listed, nor is its full public API.
- **Fix:** Dispatch on `inspect.iscoroutinefunction(store.load)` and raise `TypeError` on a mismatch. List the full API of `aio.py`.

**IR-M18. The judge split can change failure behaviour (K-M13).**
- **Code:** `judge.py:165-181`.
- **Problem:** Today `options()` runs inside the `try`. With the split, a `wait_for` around prepare, acomplete and conclude would cancel `conclude` on timeout, so `llm.error` is never recorded.
- **Fix:**
  - `prepare()` catches its own errors.
  - Wrap only `acomplete` in the timeout.
  - Pass the `TimeoutError` into `conclude(error=…)`.
  - Reuse `JUDGE_TIMEOUT_S`.
  - State whether `from_litellm` builds an `acomplete`.

**IR-M19. The Postgres schema and startup are not specified (R-M19).**
- **Problem:** Missing pieces:
  - the DDL and the `routing` column type (TEXT or JSONB);
  - how the `meta` table is seeded;
  - quoting the schema name with `psycopg.sql.Identifier`;
  - two instances starting at once (concurrent `CREATE … IF NOT EXISTS` can raise `UniqueViolation`; guard with `pg_advisory_xact_lock`);
  - what happens if both `conninfo` and `pool` are `None`;
  - pool sizes and how the async pool is opened;
  - `load()` isolation (see Stage 7 D-M4).

### Test, eval and CI design

**IR-M20. The eval baseline is not defined and is in the wrong script (R-M11, K-M4).**
- **Problem:** `eval/run.py` pools every file into one result. Grouping by scenario set and the `exact/loss/tent` columns already exist in `eval/summary.py:26-29`.
- **Fix:**
  - Put `--check-baseline` in `summary.py`.
  - Skip the TopiOCQA sets, which are git-ignored.
  - Define the `baseline.json` schema and a `--write-baseline` flag.
  - Give the exact CI command; line 751 is missing the flag.
  - Update `eval/README.md`.

**IR-M21. Test assertions are vague (R-M12, R-M13, R-M20, Y9-M4).**
- **Problem:** For the Step 0.2 interleaved test, "one consistent tree" has no stated assertions. Step 6.1 is missing cases:
  - explicit placement through route and record;
  - stale with an unchanged action;
  - a failure in `record` that is not a conflict;
  - `store=None`;
  - `explain()` showing stale;
  - a duplicate `user_message_id`.

  The Step 19.1 two-process test has no mechanism and no assertions. Line 1240-1241 mixes up a "failing" test with an "error-path" test.

**IR-M22. The contract-test harness for the sync and async stores is not designed (R-M18).**
- **Fix:** Name the fixture that wraps sync stores behind async methods, and its parameters.

### Style (plan range)

**IR-M23. Step 5 is titled "without behaviour change" but adds `duplicate=True` (Y9-M1).**
- **Lines:** 900, 910-911.

**IR-M24. The 48% figure has no metric or source (Y9-M2).**
- **Lines:** 997-998.
- **Note:** The README already says 48% (README.md:212,240). The plan should still define which metric it is.

**IR-M25. "Clear error" and "clear message" cannot be tested (Y9-M3).**
- **Lines:** 1143-1144, 1165.
- **Fix:** Name the exception type and the text it must contain.

**IR-M26. Step 9 is missing (Y9-M5, R-N2, K-Nit1).**
- **See also:** Stage 5 Z-9 and Stage 6 C-6.

---

## Nits

**Plan housekeeping**
- Step 1.1 says "Create" a file that already exists. It should say "Modify (finalize)". (R-N1, K-Nit2, Y9-N11)
- A status-line note in ADR 0001 breaks the series' blockquote convention. ADR 0002 also uses `thread_leaf`. (K-Nit3)
- Name `top_keywords` (`text.py:235-237`) as the function being renamed. (K-Nit5)
- `to_history` should be extracted from `chat.py:219-225`, not written new. (K-Nit7)
- `tree.py:32` bumps `seq` before its check, so the duplicate `ValueError` must be raised before any change. (K-Nit8)
- The `test_judge.py` entry in 6.4 changes nothing. (K-Nit9)

**Examples, README and CHANGELOG**
- Examples: Step 7.2 changes nothing in `terminal.py`. Use the `LLM_*` env-var names, not `OPENAI_API_KEY`, and say how the routing model is wired. (R-N3, R-N12, K-Nit10, K-Nit11)
- README: add a 0005 row to the "Design decisions" table, the glossary row at `README.md:97`, `--check-baseline` under Development, and the `--db` example at line 209. (R-N4, K-Nit12)
- CHANGELOG: rename `[Unreleased]` to 0.5.0, then cover the date, the tag and the publish workflow. (R-N5, K-Nit13)

**Async and Postgres details**
- `areview`:
  - use `JUDGE_TIMEOUT_S`;
  - raise when no `acomplete` was given;
  - define the `ReviewRequest` type;
  - define the error text.

  (R-N6)
- Add `anyio`, and possibly `aiosqlite`, to the dev group explicitly; `anyio` is only transitive today. (R-N7, K-Nit14, Y9-N6)
- `FakeLLM` needs an `async def` wrapper around `acompletion`. (R-N8, K-Nit15)
- `open_store`:
  - import inside the function, to avoid a circular import;
  - define the URL forms (`postgres://`, `sqlite:///rel`, `sqlite:////abs`).

  (R-N9)
- `PRAGMA user_version` and the snapshot `"schema": 1` are independent markers. Say so. (K-Nit16)

**Viewer CLI**
- Viewer options:
  - precedence is `--store` > `--db` > `BRANCHY_STORE`;
  - `--db` is no longer `required=True`;
  - update the docstring at `server.py:22-23` that says it is "the only env var";
  - `TreeViewer` needs a filter argument;
  - the ETag of a filtered viewer changes on unrelated writes.

  (R-N10, K-Nit17, K-M14)

**Specifying output and tests**
- Give the exact `explain()` line format and the panel label text. (R-N11)
- The coverage rule is not met by the tests listed. List the tests or soften the rule. (R-N13)
- The CI command lacks `--check-baseline`, and `make check` stays non-gating. (K-Nit4)

**Style: wording**
- Unclear sentences at lines 740, 936-937, 1151 and 834. (Y9-N1)
- Outcomes not stated at lines 930, 879, 1040 (unit), 1037 and 1012. (Y9-N2)
- "today's" at lines 769 and 1036 will go stale. (Y9-N3)
- "=" used as prose at lines 884, 1037 and 1039. (Y9-N4)
- Contractions at lines 975 and 1113. (Y9-N5)
- `compileall` is described as "static analysis". (Y9-N7)
- `uv sync` has no pass criterion. (Y9-N8)
- References that are not defined: "the three tables", "the no-authentication warning", "one Postgres". (Y9-N9)
- "Proposed Changes" bullets mix the imperative and the descriptive. (Y9-N10)

---

## Code claims checked and found correct (K)

- `ThreadScore` (`router.py:77`), `RoutingDecision.thread_id/threads` (:119-120), `RouterState.active_thread/thread_leaf` (:137-138), `thread_switch_evidence` (:449), `_classify` (:234-244), `ThreadRouter` (:188).
- `_NEW_CONVERSATION` (`core.py:10`), `display.explain()` "threads:" (`display.py:166`), `page.py` reads of `r.threads` (:345-348).
- The failed-save test (`test_chat_and_viewer.py:147`), and the thread mapping in `test_router.py:160-184`.
- `LiteLLMClient.complete/reply` (`llm.py:38-60`), the README Storage section, the 48% figure, and version 0.4.0.
- The private `viewer._thread.join()` (`__main__.py:34`).
