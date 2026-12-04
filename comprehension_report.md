# Stage 6: Comprehension Test — ADR 0005

Target: `decisions/0005-sdk-neutral-route-record-async-postgres.md`. FeatureRange is lines 1-735 and DetailedRange is lines 736-1257.
Reviewer: `egm-comprehension` (Mode: REVIEW). No document standard and no context files were used, because this stage tests whether the document can be read on its own.

**Author check:** compare the paraphrase below with what you meant. Where it differs from your intent, that difference is a finding.

## What this proposes

(FeatureRange, lines 1-735.) branchy currently routes, generates a reply and saves in one call, `add_message`. This document splits that call into two:

- `route()` returns a serialisable `Turn` that holds the routed branch history. It writes nothing.
- The caller then runs its own SDK model and calls `record(turn, answer)`. This saves the turn together with its full routing record.

The caller can supply its own user message id, so retries are idempotent. If someone else wrote to the conversation in the meantime, branchy keeps the original parent and only recomputes the action label. It marks the turn `stale` and sets `reclassified_from`. It never routes again.

Later releases add the following:

- **0.6.0:** `AsyncBranchingChat`, built on a shared I/O-free `core.py` and using aiosqlite.
- **0.7.0:** an optional `PostgresStore` / `AsyncPostgresStore` that copies the current SQLite schema.

The document also renames terms. "Thread" will mean the whole conversation and "topic" a branch inside it, and the old names keep deprecated aliases for one release.

(DetailedRange, lines 736-1257.) The detailed plan sets up CI and a rules-only eval baseline first. Then:

- **0.5.0:** the renames, `Turn` and `core.py`, route/record with an LRU cache and per-conversation locks, the split of the store package, tests, an OpenAI SDK example and docs.
- **0.6.0:** the judge split into prepare/conclude/areview, async LiteLLM calls, the async store protocol and SQLite store, `AsyncBranchingChat` and contract tests.
- **0.7.0:** the Postgres stores, `open_store()`, the schema-version baseline, the viewer options `--store`, `--thread` and `BRANCHY_STORE`, packaging and a Postgres CI job.

## How the existing system works, per this document

branchy 0.4.0 stores each chat as a tree of messages in SQLite. It uses the tables `trees`, `nodes` and `stickers`, plus a per-conversation version number that guards against conflicting writes.

On each new user message, the rules (`ThreadRouter`) pick a branch. When the rules mark a placement TENTATIVE, a LiteLLM check reviews it, which takes about 1 s. `add_message` then generates the reply with LiteLLM and saves both messages. On a save conflict, today's code routes the message again.

Placing a message with `reply_to=` records it as `decided_by="explicit"` and drops the scores. To get the history before a reply, a caller must use the private `_sync()`/`_route()`. Everything is synchronous, and each process keeps its own SQLite file.

## Findings

### Major

**C-1. G3 promises more than §4 delivers (lines 104-106 vs 338-359, 196-200).**
- G3 says that calling `route()` again with the same message id "returns the stored result" and "does not route again".
- But `route()` never writes (line 359), so a replay can happen only after `record()` has run.
- If an SDK retries after a crash between `route()` and `record()`, the turn is routed again. This is the common retry case in Problem 2. The LLM check may also run again and choose a different placement.
- **Fix:** limit G3 to "after `record()` has succeeded", and say what happens on a retry before `record()`.

**C-2. The document's identity refers to itself (lines 1, 391, 707, 773-786).**
- The file is `decisions/0005-…md`, titled "ADR 0005".
- Step 1.1 says to create this same file, in the format of ADRs 0001-0004.
- Lines 391 and 707 cite "ADR 0005" from inside ADR 0005.
- **Fix:** state whether this file is the ADR or the design document that produces the ADR.

**C-3. Action labels and TENTATIVE/FIRM are never defined (lines 38, 209-211, 300, 369-372, 931-933).**
- The conflict policy depends on recomputing the action label, for example `CONTINUE` → `FORK`. The document never lists the actions or says when each one applies.
- FIRM and TENTATIVE are only implied.
- **Fix:** add a short glossary entry for both, or link the specific section of ADR 0002 or 0004.

**C-4. "Stickers" and "active topic" are undefined (lines 161, 450, 507, 724).**
- Stickers drive Known Limit 1 and the Option B future work, but the document never says what a sticker is.
- **Fix:** give a one-line definition of each term.

**C-5. The `route()` steps never describe `reply_to=` or `new_topic=` (lines 338-359, 102-103).**
- The six steps in §4 always run the rules and the check.
- They do not say whether explicit placement skips them, what `decided_by` becomes, or how the §5 re-apply treats an explicit turn that went stale.
- **Fix:** add a step to §4 and a note to §5 that cover the explicit path.

### Nit

- **C-6. Step 9 is missing (lines 739, 1019-1026).** The steps jump from 8 to 10. Renumber them, or say that the gap is intentional.
- **C-7. The `core.py` signatures in the §2 diagram (lines 278-281) differ from those in Step 3.2 (lines 850-856).** The differences are `plan_route`, `check_duplicate`, the `reapply` arguments and the `build_turn` arguments.
- **C-8. §4 and §5 (lines 351, 370) still use `ThreadRouter`,** although Step 2.1 renames it to `TopicRouter` in the same release. `_classify` is used without saying what it computes.
- **C-9. Several eval terms are undefined (lines 159, 767, 998, 1245):** "history-lost", "topic return" and "48% topic-return accuracy".
- **C-10. Reviewer and process names are undefined (lines 155, 559, 567, 575, 585, 597, 617, 713):** "inventive lens", "zoom-out" and "Goldfish findings". Either explain them or drop the attributions.
- **C-11. "Option A" is used before it is defined (lines 164, 508, 691).** Only Options B and C get labels, in Alternatives I and J. Name Option A as "keep current schema" where it first appears.
- **C-12. Several names appear without explanation (lines 810, 835, 890-891, 1096-1097):** `thread_switch_evidence`, `_NEW_CONVERSATION`, "snapshot provider", `viewer_app()`, `list_trees`, `snapshot_all` and `global_version`.
- **C-13. The release table and Step 0.2 disagree (line 500 vs lines 757-761).** The "Before 0.5.0" row lists replay tests, but replay does not exist until 0.5.0 and Step 0.2 contains no replay test.
- **C-14. The line "amends ADR 0001 (explicit placement, …)" (lines 9-10) is never explained.** The document does not say what changes.

## Overlap with Stage 5

- C-1 = Z-7
- C-2 and C-14 = Z-1
- C-6 = Z-9
- C-7 = Z-2

Each was found again, independently, by a reader who had only the document.
