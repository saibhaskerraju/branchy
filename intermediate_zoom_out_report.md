# Stage 8: Intermediate Zoom-Out Review — ADR 0005

**Target:** `decisions/0005-sdk-neutral-route-record-async-postgres.md`, the full file (lines 1-1257), unchanged since Stage 5.
**Reviewer:** `egm-zoom-out`, using the `zoom-out-standard`.
**Inputs:**
- `zoom_out_report.md`
- `comprehension_report.md`
- `critic_report.md`
- the baseline source files and `concepts_brief.md`

No false compromise detected. Where a fix is rejected below, the reason is scope, and a cheaper fix is given in its place.

## Headline (Major): the tree cache causes most of the Stage 7 design Majors

**Scope:**
- §5, steps 4 and 6 (lines 373-381)
- §7 (lines 414-422)
- §8 (line 434)
- G5
- Step 4.1 (lines 878-879)
- Step 12.1 (line 1077)

**Findings with the same root:**
- D-M1: locks are lost when a cache entry is evicted.
- D-M2: the lock is held across the LLM check.
- D-M5: cancellation breaks G5.
- D-M7: with `store=None`, eviction loses data.
- The G5 "reload on failure" path.

The root they share is one tree per conversation that is both shared and mutable, guarded by an in-process lock that lives inside an evictable cache entry. That design gives two concurrency mechanisms: in-process locks, and the store's version check. Only the version check works across processes, and CUJ 6, the main deployment, depends on that.

**The source brief already says this.** `concepts_brief.md:85-86` says `record()` "must change the in-memory tree only after the save succeeds, or work on a copy". §5 step 4 does the opposite: it applies the turn in memory, saves, and reloads if the save fails. The brief also asks for "short per-conversation locks" (`concepts_brief.md:10`), but `route()` holds the lock for up to the 10 s check timeout.

**Simpler shape.** It keeps one object for many conversations, the cache, and "never route again".
1. Cache entries are read-only snapshots, each stamped with its version. Nothing mutates a cached tree.
2. `route()` reads a snapshot. It takes no lock.
3. `record()` applies the turn to a private copy and saves it with the version check. It puts the copy in the cache only after the save succeeds, as a single dict assignment.
4. Conflicts inside one process and conflicts across processes take the same path: the version check, then a reload, then idempotency step 2.

**Effect:**
- D-M1 and D-M2 disappear, because there are no locks.
- D-M5 disappears, because cancellation leaves no partial state.
- G5 holds by construction, so §5 step 6 can be deleted.
- Eviction is harmless whenever a store exists.
- `ConversationTree` already has its own `RLock` (`tree.py:19`).

**Even simpler (offered, not insisted on).** In CUJ 6, consecutive messages land on different instances, so most calls reload anyway (line 509). Dropping the tree cache entirely would also meet every goal. In that version, every call loads the tree, and only the bounded router memo is kept.

**Doc changes:**
- Rewrite the Locks bullet in §7 as: "Cached trees are read-only snapshots; `record()` works on a copy and publishes it after a successful save. The store's version check is the only concurrency control."
- Delete §5 step 6.
- Delete "LRU holds asyncio.Locks" from Step 12.1.
- Add copy-on-write to the alternatives.

## 1. Stage 6/7 fixes: adopt, simplify or reject

### Reject or replace

| Finding | Recommendation |
|---|---|
| D-M1, D-M2, D-M5 (lock maps, re-taking the lock around `conclude()`, synchronous eviction) | Replace with the copy-on-write shape above. |
| D-M10 (`record()` returns a result object) | Keep `-> message_id`. Add `answer_matches` to the `record.duplicate` log event, and document "first recorded answer wins" in §5. |
| I-1 (`load_since` via `hasattr`, sticker upserts) | Defer it. No bottleneck has been measured, and it adds a capability to the store protocol. Fix the claim at lines 507-510 and 689-691 to read: "We reload in full. Incremental load is possible on the current schema and is deferred." |
| S-M1 (four-column Risks table) | Rename §13 to "Known limits and risks". Add two bullets: running out of the 5 retries, and the size of the Postgres pool. Add a full `##` section only if the standard demands one, and then fold §13 into it. |
| D-M12 / I-3 / Y-M4 (per-step executor rules) | Use one rule for all of `core.py`. Either run it inline and restate G7 as "no call waits on store I/O or the LLM check on the event loop; routing CPU (~10-25 ms at N messages) runs inline", or keep exactly one executor hop for the rules step. |
| D-M6 (`thread_id=` on eight methods) | Step 4.1 already covers `show_tree`, `explain`, `describe` and `message_id` (lines 888-889). Add one sentence instead: "`tree`, `last_reply` and views without `thread_id=` refer to the constructor's default conversation." |
| Z-8 (`StoreConflict(duplicate=True)`) | Drop it. It is never reached, and it is the only addition to the store contract. |

### Adopt, kept minimal

- **D-M4:** `load()` runs inside one read transaction. This becomes part of the store contract.
- **D-M3:** `AsyncSQLiteStore` gets one `asyncio.Lock` that serialises transactions and loads. No connection pool.
- **D-M9:** `record()` checks that the target is `None` or an existing assistant node in `turn.thread_id`. Without the check, `_classify` raises `KeyError`, or `tree.py:46` creates an orphan node.
- **D-M8 / I-2:** Bound `_features` and `_bg_cache` as memos keyed by message id. Message content never changes, so evicting an entry is safe. The codebase already does this with `lru_cache` (`porter.py:166`, `embed.py:117`). Reject I-2's version, which changes the router's signatures.
- **D-M7:** With `store=None`, nothing is evicted, and memory is unbounded. Document this in one sentence.
- **D-M11:** The alias half is already in Step 2.3 (line 831). Adopt only the polling half: require `--thread` for `postgresql://`.
- **Also adopt:**
  - C-5: one sentence about the explicit path.
  - D-N1: keep `user_message`.
  - D-N2.
  - C-1 = Z-7: narrow G3.
  - Y-M3: cite sources, and use "typically 1 s, at most 10 s".
  - S-B1: give a trade-off and a link instead of naming people.
  - S-M3 / Y-M1: delete the resolved Open Questions.
  - Z-3: rename only the public surface.
  - Z-5.
  - Z-11.

## 2. Conflicts between findings

- **Major: Z-3 against C-8.** Resolve in favour of Z-3. §4 and §5 keep `ThreadRouter`. Step 2.1 drops the `TopicRouter`, `TopicScore` and `RouterState` renames, and Step 6.3 shrinks to match.
- **Major: Z-4 against C-12.** Resolve C-12 by deleting the code-level names (`_NEW_CONVERSATION`, `snapshot_all`, `list_trees`, `global_version`, "snapshot provider") rather than defining them. Domain terms are different: action labels, FIRM/TENTATIVE, sticker and topic return all need definitions (C-3, C-4, C-9). Give them in a glossary of at most five lines, or link ADR 0002/0004.
- **Nit: Z-1 / C-2 / S-N4 / Y-M5 / S-N9 are one decision.** The cheapest fix is that this file is ADR 0005. Drop Step 1.1 (lines 771-786). Replace the self-citations with "this ADR" (lines 390, 501, 707). Add the amendment statement for ADR 0001 and the statement that "thread" now reads as "topic".
- **Author decisions:** no finding reopens native async, keeping the schema, never re-routing, or one object for many conversations. I-1 comes closest to the schema decision, so defer it. D-M2 shows that the ADR breaks the author's own "short locks" decision, and the copy-on-write shape restores it.

## 3. New issues at the level of the whole document

- **Major: the duplication between the Technical Plan and the Detailed Plan is already producing false findings.** D-M6, D-M11 and C-8 are partly answered in Steps 4.1, 2.3 and 2.1, but the Stage 7 reviewers read only lines 1-735. Describe each interface once, in the Technical Plan, and have each Step list its files plus "per §N". Apply every fix to that single copy.
- **Major: there is no stated concurrency model.** Locks (§7), the version check (§9), `stale` (§6) and the cache are each described separately. Add one paragraph to §7: "Correctness rests only on the store's version check; caches are performance only."
- **Nit:** the gap in step numbering is still there (Z-9 = C-6).
