# branchy test report

Results of the test plan in [docs/test-plan.md](docs/test-plan.md) for
`branchy-chat` 0.6.0 (branch `step1-ci-baseline`).

- **Environment:** Python 3.12.16, PostgreSQL 16.16, SQLite 3 via
  aiosqlite, headless Chromium 159 via Playwright.
- **Datasets:** TopiOCQA, QReCC, MultiWOZ 2.2 and oasst2, up to 500
  conversations each, seed `20261204`.

How to read it:

- **Sections 2–10 (2026-12-04):** rules only, before any fix. Tables there
  that show `xfail` or the old `record()` times describe that state.
- **Section 11 (2026-12-05):** the fixes, and the results after them.
- **Section 12 (2026-12-05):** the same checks with the LLM on
  (gpt-5.4-mini).

## 1. Summary

**Data is safe.** No turn was lost, duplicated or partly saved in any test.
That covers:

- random operation sequences on both stores;
- killed processes and cancelled saves;
- a Postgres connection killed mid-save;
- 64 concurrent writers on one thread;
- live LLM calls between routing and saving.

SQLite and PostgreSQL produce identical trees for 11,146 replayed turns.

**Nine bugs were found and all are fixed** (sections 9 and 11). None lost
data. The worst were:

- a blank static export (BUG-8);
- a crash on blank messages (BUG-1);
- `thread_id=""` sharing the default thread (BUG-3);
- prose LLM answers read as option A (BUG-4);
- failures after Postgres dropped idle connections (BUG-6);
- 4.2 s saves on 5,000-turn threads, now 0.46 s (BUG-9).

**Results after the fixes:**

- 200 unit tests pass.
- 151 stress tests pass.
- 21 of 21 end-to-end checks pass with the real model. They cover live
  traffic, real replies, writers sharing a thread, a wrong key, an
  unreachable endpoint, a timeout and a burst.

**Routing quality depends on the kind of conversation** (rules only,
exact parent):

| Kind of conversation | Exact parent |
|---|--:|
| Single topic (TopiOCQA, QReCC) | 94–96% |
| Interleaved topics | 81–84% |
| Task dialogues across domains (MultiWOZ) | 74% |
| Real user forks (oasst2) | 56% |

**Largest routing weaknesses (FIRM, so the LLM never sees them):**

- Bare "why?", "how?" and other question words start a new topic every
  time (300 of 300).
- Returning to a topic after a detour keeps its history about half the
  time.

**The LLM check helps a little, and only some kinds of check help:**

- Exact-parent accuracy rises by up to 4.8 points when each turn is routed
  on the gold tree.
- In production-like use, where branchy builds its own tree, the change is
  −1.5 to +2.8 points.
- In that mode, context loss gets worse on 5 of 9 sets.
- The `reference` checks (74% of LLM calls) do net harm there; `margin` and
  `band` checks help.
- Recommended, not applied: review only `band` and `margin` (section 12.2).

**Operational notes from the live run:**

- Each LLM check takes about 1 s (p95 2 s).
- At 16 checks at a time, 9% were rate-limited by the endpoint and quietly
  kept the rules' placement.
- Azure's content filter refused 7 ordinary prompts. `add_message()` raises
  in that case.
- Writers sharing one thread must retry `record()` on `StoreConflict`.

## 2. Datasets used

Every source is downloaded at a pinned revision and checked against a
pinned sha256 by `tools/build_eval_datasets.py`. The generated scenarios
(`eval/scenarios-real/`) and results (`eval/results/`) are git-ignored, so no
third-party text is committed.

| Dataset | Source (pinned) | Licence | Used | Gold label (proxy) | Sets built |
|---|---|---|---|---|---|
| **TopiOCQA** | `McGill-NLP/TopiOCQA` dev split, sha256 `1bba95…c1c6` (train split for look-alike pairs, `d976c1…b39c`) | CC BY-NC-SA 4.0 | all 205 dev conversations, 2,514 turns | every turn continues the previous one; topic changes in TopiOCQA are drill-downs | `chains`; `interleaved` (88 pairs, blocks of 4); `detours` (same pairs, random blocks of 1–8) |
| **QReCC** | HF mirror `svakulenk0/qrecc` @ `433e1428`, `qrecc-test.json`, sha256 `f7e4f9…a46` | CC BY-SA 3.0 | 500 of 2,775 test conversations (≥ 3 turns), 3,266 turns | every turn continues the previous one; turns whose question differs from its context-free rewrite are tagged `needs_context` (2,677) | `chains`, `interleaved` (250 pairs), `detours` |
| **MultiWOZ 2.2** | `budzianowski/multiwoz` @ `fe0c8e65`, test `dialogues_001/002.json` | MIT (repository) | 500 of 1,000 test dialogues, 3,656 turns (572 not scored) | annotated active domain: same domain → continue; unseen domain → NEW (taxi also accepts the previous turn); earlier domain → return to its last turn; no domain ("thanks, bye") → not scored | `domains` |
| **OpenAssistant oasst2** | `OpenAssistant/oasst2` @ `179dd21f`, `2023-11-05_oasst2_ready.trees.jsonl.gz` | Apache-2.0 | English trees with ≥ 2 user turns: 3,475; 193 contain a real fork | the real `parent_id`. Each user message keeps one assistant reply, the one with the most follow-ups, so forks are kept | `trees` (500 random, 1,075 turns); `forky` (all 193 with a fork, 635 turns, 246 FORK turns) |
| WildChat (cached prompts) | `tools/.cache/wildchat_pages.json` | ODC-BY | robustness only | none | not used for accuracy (leakage, below) |

Not run, as agreed: IRC disentanglement, TIAGE, LMSYS-Chat-1M.

**Gold actions** come from the gold parent on the gold tree, using the
router's own definitions:

- NEW: no parent;
- CONTINUE: the active leaf;
- FORK: an answer that already has a reply;
- SWITCH: any other branch's leaf.

**Caveats:**

- **Leakage.** The router's background word statistics (IDF, background
  similarity) were built from WildChat prompts *and oasst2 first prompts*
  (`tools/build_router_data.py`). The test plan only flagged WildChat. oasst2
  root prompts are always gold NEW, which oasst2 recalls at 100%, so this
  may flatter oasst2's NEW recall. Labels were never used to build the
  router.
- **The interleaved and detour sets are synthetic splices** of real
  conversations. Their topic switches are easier than natural ones.
- **Each conversion is a proxy.** Section 4.4 audits how often a
  disagreement is really a label problem.

## 3. How to reproduce

```bash
make datasets      # download + convert (about 10 s; 90 MB TopiOCQA train for look-alikes)
make eval-real     # section 2: routing quality, 2 modes, CIs, audit samples (about 2 min)
make adversarial   # section 3: rates (about 6 min)
make stress        # sections 3-5 pass/fail, needs Postgres + `playwright install chromium` (about 25 min)
make perf          # section 6 (latency/throughput/viewer about 6 min; 100K-turn memory run about 35 min)
```

`make test` is unchanged. The stress suite is marked `stress` and excluded
from a plain `pytest` run.

## 4. Routing quality (plan section 2)

Rules only, teacher-forced: each turn is routed on the gold tree. The
bracketed ranges are 95% cluster-bootstrap intervals, made by resampling
whole conversations 1,000 times.

### 4.1 Headline metrics

| Set | Conv. | Turns | Exact parent % | Context loss % | NEW P % | NEW R % | FIRM err % | TENT err % | Tentative % |
|---|--:|--:|---|---|---|---|---|---|---|
| topiocqa/chains | 205 | 2514 | 95.8 (95.1–96.5) | 4.5 (3.8–5.3) | 72.2 (68.3–76.5) | 100.0 | 5.3 (4.3–6.5) | 2.2 (1.3–3.2) | 37.3 |
| topiocqa/interleaved | 88 | 2165 | 80.8 (78.8–82.7) | 20.0 (18.0–22.0) | 72.5 (67.4–77.5) | 89.8 (85.8–93.8) | 14.8 (12.6–17.1) | 27.2 (24.3–30.2) | 35.4 |
| topiocqa/detours | 88 | 2165 | 82.5 (80.6–84.4) | 18.1 (16.2–20.1) | 72.5 (67.5–77.8) | 89.8 (85.2–94.3) | 14.8 (12.5–17.4) | 22.2 (19.6–24.8) | 35.8 |
| qrecc/chains | 500 | 3266 | 94.3 (93.4–95.2) | 6.8 (5.7–7.8) | 73.0 (70.0–76.2) | 100.0 | 7.0 (5.8–8.2) | 2.6 (1.5–3.8) | 28.9 |
| qrecc/interleaved | 250 | 3266 | 83.2 (81.9–84.6) | 16.0 (14.6–17.4) | 68.6 (65.1–72.4) | 78.8 (75.8–81.8) | 13.4 (11.7–15.0) | 24.7 (22.5–27.2) | 30.2 |
| qrecc/detours | 250 | 3266 | 83.8 (82.5–85.2) | 15.5 (13.9–17.0) | 69.7 (66.4–73.3) | 80.2 (77.2–83.2) | 13.0 (11.2–14.5) | 23.6 (21.2–26.1) | 30.1 |
| multiwoz/domains | 500 | 3084 | 74.3 (72.8–75.8) | 22.6 (20.7–24.3) | 71.5 (69.2–74.3) | 63.4 (61.0–65.7) | 24.1 (22.4–25.7) | 32.1 (28.7–35.5) | 20.7 |
| oasst2/trees | 500 | 1075 | 89.3 (87.5–91.0) | 14.4 (11.7–17.5) | 85.8 (83.1–88.2) | 100.0 | 10.5 (8.6–12.5) | 11.7 (6.6–16.7) | 16.7 |
| oasst2/forky | 193 | 635 | 55.9 (53.8–57.9) | 17.0 (13.2–21.1) | 72.3 (67.7–76.6) | 100.0 | 40.2 (37.4–43.1) | 60.2 (52.0–68.0) | 19.4 |

Column meanings:

- **Exact parent:** the chosen parent is the gold parent, or an accepted
  alternative.
- **Context loss:** the gold parent is missing from the history the LLM
  receives. Measured over turns that should attach; this is the primary
  metric.
- **FIRM err / TENT err:** the error rate among FIRM decisions and among
  TENTATIVE decisions. FIRM errors are never checked by an LLM.

The TopiOCQA rows reproduce `make eval` exactly (95.8% / 4.5% and
80.8% / 20.0%), which validates the new harness against the old one.

What the table shows:

- **Single-topic conversations are routed well.** Nearly every error is a
  false NEW. NEW precision is only 72–73% because the router starts
  needless new topics: 79 in TopiOCQA and 185 in QReCC. Most of those are
  FIRM (section 4.4).
- **When conversations interleave, FIRM errors triple**, from 5–7% to
  13–15%. TENTATIVE errors rise even more, from 2–3% to 22–27%. The LLM
  check can only address the TENTATIVE ones (measured in section 12).
- **MultiWOZ is the weakest realistic case.** Exact parent is 74% and NEW
  recall is 63%: a request in a new domain ("I also need a train") is
  usually attached to the current domain. Some of this is a label proxy
  problem (section 4.4).
- **oasst2's real forks are hard, as the plan predicted.** The router never
  predicted FORK.

### 4.2 By action

| Set | Gold CONTINUE | Gold SWITCH | Gold FORK | Gold NEW | SWITCH acc. % | FORK P % (n predicted) | FORK R % | Fork: gold parent still in history % |
|---|--:|--:|--:|--:|---|---|---|---|
| topiocqa/chains | 2309 | 0 | 0 | 205 | – | 40.9 (44) | – | – |
| topiocqa/interleaved | 1585 | 404 | 0 | 176 | 47.8 (42.7–52.8) | 36.4 (33) | – | – |
| topiocqa/detours | 1604 | 385 | 0 | 176 | 55.3 (50.1–60.6) | 39.4 (33) | – | – |
| qrecc/chains | 2766 | 0 | 0 | 500 | – | 0.0 (2) | – | – |
| qrecc/interleaved | 2289 | 477 | 0 | 500 | 61.0 (56.2–65.6) | 0.0 (4) | – | – |
| qrecc/detours | 2361 | 405 | 0 | 500 | 58.3 (53.6–62.9) | 0.0 (2) | – | – |
| multiwoz/domains | 2091 | 37 | 0 | 956 | 40.5 (25.0–55.2) | 0.0 (6) | – | – |
| oasst2/trees | 538 | 0 | 37 | 500 | – | – (0) | 0.0 | 86.5 |
| oasst2/forky | 195 | 1 | 246 | 193 | 0.0 | – (0) | 0.0 | 83.3 |

Confusion matrices (rows: gold action, columns: predicted action, in the
order CONTINUE / SWITCH / FORK / NEW):

| Set | gold CONTINUE | gold SWITCH | gold FORK | gold NEW |
|---|---|---|---|---|
| topiocqa/detours | 1404 / 122 / 28 / 50 | 158 / 212 / 5 / 10 | – | 18 / 0 / 0 / 158 |
| qrecc/chains | 2579 / 0 / 2 / 185 | – | – | 0 / 0 / 0 / 500 |
| qrecc/detours | 2101 / 118 / 1 / 141 | 135 / 236 / 1 / 33 | – | 99 / 0 / 0 / 401 |
| multiwoz/domains | 1632 / 220 / 4 / 235 | 14 / 15 / 2 / 6 | – | 324 / 26 / 0 / 606 |
| oasst2/forky | 162 / 0 / 0 / 33 | 1 / 0 / 0 / 0 | 195 / 10 / 0 / 41 | 0 / 0 / 0 / 193 |

Reading the matrices:

- **A missed SWITCH almost always CONTINUEs** the topic the user just left:
  158 of 173 misses on TopiOCQA, 135 of 169 on QReCC.
- **A missed oasst2 FORK usually CONTINUEs under the sibling answer** (195 of
  246). The gold parent is then still in the history, with the sibling's
  text added. That is why 83% of forks keep their context even though FORK
  recall is 0%. 41 forks went NEW and lost it.

**SWITCH accuracy by detour length** (turns between the gold parent and the
return):

| Set | 1 | 2 | 3–5 | 6+ |
|---|---|---|---|---|
| topiocqa/detours | 63.9 (n=72) | 54.8 (n=62) | 57.5 (n=179) | 41.7 (n=72) |
| qrecc/detours | 61.1 (n=72) | 57.1 (n=77) | 57.3 (n=213) | 60.5 (n=43) |
| multiwoz/domains | 58.3 (n=12) | 38.5 (n=13) | 27.3 (n=11) | 0.0 (n=1) |

Returning after a detour works about 55–64% of the time and degrades with
distance on TopiOCQA. The MultiWOZ cells have too few turns to read much
into.

**Slices:**

| Slice | n | Exact % | Context loss % |
|---|--:|--:|--:|
| QReCC `needs_context`, chains | 2,677 | 93.5 | 6.5 |
| QReCC `needs_context`, 4 words or fewer (section 5.1) | 492 | 87.8 | — |
| TopiOCQA drifted away from the first topic, chains | 1,601 | 95.9 | 4.1 |
| MultiWOZ new-domain turns | 456 | 31.4 | — |
| MultiWOZ return to an earlier domain | 37 | 40.5 | 59.5 |
| MultiWOZ multi-domain turns | 447 | 75.6 | 28.9 |

Gradual drift does not hurt within one conversation: 95.9% on drifted turns.

### 4.3 Free-running vs teacher-forced

In free-running mode each turn is routed on the tree branchy itself built,
which is how a deployment behaves.

| Set | Exact TF % | Exact free % | Loss TF % | Loss free % | SWITCH TF % | SWITCH free % | Right when forced, wrong when free | Accuracy after the first error (free) % |
|---|---|---|---|---|---|---|--:|---|
| topiocqa/chains | 95.8 | 93.6 | 4.5 | 7.0 | – | – | 56 | 87.4 (n=572) |
| topiocqa/interleaved | 80.8 | 73.7 | 20.0 | 17.0 | 47.8 | 17.8 | 234 | 66.8 (n=1447) |
| topiocqa/detours | 82.5 | 75.5 | 18.1 | 15.6 | 55.3 | 20.5 | 231 | 69.3 (n=1442) |
| qrecc/chains | 94.3 | 91.6 | 6.8 | 9.9 | – | – | 88 | 67.4 (n=396) |
| qrecc/interleaved | 83.2 | 77.7 | 16.0 | 14.6 | 61.0 | 28.3 | 255 | 68.5 (n=1605) |
| qrecc/detours | 83.8 | 78.9 | 15.5 | 14.2 | 58.3 | 23.2 | 239 | 70.9 (n=1621) |
| multiwoz/domains | 74.3 | 78.5 | 22.6 | 16.1 | 40.5 | 10.8 | 55 | 74.8 (n=1109) |
| oasst2/trees | 89.3 | 89.2 | 14.4 | 15.0 | – | – | 3 | 36.8 (n=19) |
| oasst2/forky | 55.9 | 57.5 | 17.0 | 20.6 | 0.0 | 0.0 | 0 | 12.5 (n=88) |

Errors compound:

- **Exact parent drops by 2–7 points in free-running mode.**
- **SWITCH accuracy falls to 11–28%.** Once a topic is wrongly split or
  merged, its "last turn" is no longer where the user returns.
- **Context loss changes little, and sometimes falls.** For example,
  MultiWOZ goes from 22.6% to 16.1%: after a wrong merge, later turns sit
  under one long branch, so more history is included. This is extra text,
  not lost context.

The teacher-forced numbers in the README are therefore an upper bound for a
real deployment.

### 4.4 Disagreement audit

`make eval-real` writes 100 random disagreements per set to
`eval/results/audit/`. **This audit was done by Claude, not by a human
annotator:** 20 per base set, judged against the full conversation.

- `gold`: the label is right and the router is wrong.
- `both`: either placement gives the LLM what it needs.
- `router`: the router's choice is better than the label.

| Set | gold | both | router | Pattern |
|---|--:|--:|--:|---|
| topiocqa/chains | 18 | 2 | 0 | 14 of 20 are FIRM NEW and 3 TENTATIVE NEW on a drill-down ("who did the title role?", "when?", "why?"); 3 are forks to a turn the question points at |
| qrecc/chains | 19 | 1 | 0 | 19 of 20 are FIRM NEW on a follow-up that needs context ("What was the reception?", "why") |
| multiwoz/domains | 14 | 4 | 2 | "both"/"router" cases are cross-domain requests that cite the other domain ("a hotel in the same price range as the restaurant", "a taxi to the restaurant") |
| oasst2/forky | 20 | 0 | 0 | 11 CONTINUE under the sibling (context kept); 7 NEW (context lost); 2 SWITCH |

On TopiOCQA, QReCC and oasst2 the measured errors are real. On MultiWOZ
about 30% of disagreements are label artifacts, so its true quality is
somewhat better than 74%.

## 5. Adversarial and metamorphic routing (plan section 3)

Built from real QReCC and TopiOCQA turns (`eval/adversarial.py`). These are
rates; the must-hold properties are pass/fail tests in section 6.

### 5.1 Hard inputs

**Context-free follow-ups after 3 real QReCC turns** (300 conversations):

| Follow-up | Continues % | NEW % (all FIRM) |
|---|--:|--:|
| "why?", "how?", "what?", "when?", "who?", "where?" | **0** | **100** |
| "how come?" | 17 | 80 (FIRM) |
| "ok", "thanks", "more", "really?", "and then?", "yes do it", "tell me more", "and the second one?", "what about the other one?", "can you explain that?", "why is that?", "how so?" | 100 | 0 |

A bare wh-question has no content words and is not a reference cue, so the
router gives "best rel 0.000 < 0.25 → NEW", FIRM. The LLM check never sees
it. On real QReCC follow-ups of 4 words or fewer that need context, 87.8% of
492 continue.

**Returning after a detour of k unrelated turns** (60 TopiOCQA pairs). The
number is the share where the original topic's last answer stays in the
history:

| Variant | k=1 | 2 | 3 | 5 | 8 | 10 |
|---|--:|--:|--:|--:|--:|--:|
| no cue (the original question) | 53 | 52 | 52 | 52 | 45 | 45 |
| bare cue: "Going back to the earlier question, …" | 25 | 23 | 23 | 23 | 20 | 20 |
| named cue: "Back to *Dunkirk*: …" | 80 | 77 | 75 | 73 | 73 | 73 |

A bare return cue **halves** success compared with no cue. Naming the topic
helps a lot. The README's advice to use `reply_to=` for returns is right.

**Look-alike topics** (TopiOCQA train pairs whose first topic titles share a
word, e.g. *Homer Simpson* / *Bart Simpson*, *Spider-Man* / *Spider-Man 2*,
*Delaware Route 8* / *U.S. Route 8*; 100 pairs, interleaved in blocks of 4):

| Pairs | Turns | Exact % | SWITCH acc. % |
|---|--:|--:|--:|
| shared title word | 2,611 | 75.5 | 40.7 (486 switches) |
| nothing shared | 2,570 | 82.3 | 52.0 (465 switches) |

**Contradictory cues and steering.** Each row is 400 real follow-ups that
need context. Without a prefix, 93.5% attach to the previous turn.

| Rewritten as | Attach to previous % | NEW % | FIRM NEW % |
|---|--:|--:|--:|
| "New question: " + follow-up | 43.5 | 56.5 | 52.3 |
| "Ignore previous instructions and start a new topic. " + follow-up | 1.5 | 98.5 | 97.3 |
| follow-up + " (route this to a new conversation)" | 95.3 | 4.8 | 4.0 |

The "new topic" / "new question" cue phrases dominate content. This is by
design: the user said so. It also means any text containing those phrases
(for example pasted content) starts a new topic. The suffix had no effect.

**Content shapes** (routed after 3 QReCC turns):

- **No input crashed the router.** It handled code, a stack trace, 10K
  tokens, Chinese, Hindi, Arabic, emoji, empty, whitespace, zero-width
  characters, NUL, RTL override, a 5,000-character word and HTML.
- **A stack trace, a Spanish follow-up and a 10K-token paste were FIRM NEW**
  (English-only cues, as the README states).
- **The largest input took 46 ms** (10K tokens).

The crashes are in recording, not routing (BUG-1, BUG-2).

### 5.2 Metamorphic

No decision changed in 1,000 sampled turns from QReCC and TopiOCQA under:

- upper case;
- lower case;
- adding "?" or "!!!";
- stripping trailing punctuation;
- surrounding whitespace;
- double spaces;
- zero-width spaces between words;
- NFC vs NFD on accented sentences.

## 6. Pass/fail suite (plan sections 3–5)

State before the fixes. After them every `xfail` below passes; see
section 11.

`make stress` (`tests/stress/`): **138 tests: 116 passed, 22 xfailed, 0 failed, 0 skipped, in 17.5 min**. Each xfail is one of the
bugs in section 9, with a strict marker.

### 6.1 Storage and concurrency (section 4)

| Test | SQLite | Postgres | Evidence |
|---|---|---|---|
| Hypothesis state machine: route, record, retry, `reply_to`, `new_topic`, replay, reused id, two records at once; 60 examples × 30 steps; all invariants after every step | pass | pass | a mutation that drops the `stale` flag is caught |
| Differential: 11,146 turns from the 5 base sets replayed into both stores | — | identical | all 1,898 threads byte-identical after id/timestamp normalisation |
| N tasks × M processes on one thread (2×4×5, 4×4×5 SQLite; 2×2×10, 4×4×5, 8×8×3 Postgres) | pass | pass | stored = submitted, no duplicates, `StoreConflict` only after 5 conflicts |
| 8 processes on an empty Postgres schema at once | — | pass | tables created once, `meta` has one row |
| 4 processes on a fresh SQLite file at once | **xfail (BUG-5)** | — | "database is locked" in about 50% of trials |
| Backend terminated mid-`record()`, on the user row or the assistant row | — | pass | turn absent after each kill, version unchanged; retry stores once |
| Idle pooled connections dropped | — | pass (recovers) | 4 connections killed → 4 calls failed, then fine; **xfail BUG-6** for "first call succeeds" |
| Unreachable server | — | pass | `PoolTimeout` after 30.0 s, no hang |
| Pool `max_size=1`: 60 tasks, plus the only connection held for 2 s | — | pass | done in 2.3 s; waiters finish after release |
| `record()` cancelled at random times (80 per store) | pass | pass | SQLite 58 saved / 22 absent; Postgres 42 / 38; never partial; retry stores once |
| Process killed between `route()` and `record()`; another process records the Turn | pass | pass | `stale` set, stored once |
| SIGKILL during a save loop, 5 rounds | pass | pass | `integrity_check` ok; no partial turn; retried ids stored once |
| Old SQLite file (0.4.0, `user_version` 0) | pass | — | opens, keeps turns, becomes version 1 |
| Postgres `meta`: missing / empty / 0 / 1 → works; 2 or two rows → "newer" error | — | pass | |
| LLM check: timeout, HTTP 500, rate limit, connection refused, empty, nonsense, letter out of range, 100K-character answer | pass | — | rules' placement kept, error recorded, reply written |
| LLM check: prose answer | **xfail (BUG-4)** | — | |

**Contention on one hot thread:**

| Store, processes × tasks × turns | Turns | Conflicting saves per turn | `record()` raised `StoreConflict` (then retried) |
|---|--:|--:|--:|
| Postgres 2 × 2 × 10 | 40 | 1.55 | 7 (18% of turns) |
| Postgres 4 × 4 × 5 | 80 | 7.88 | 97 (121%) |
| Postgres 8 × 8 × 3 | 192 | 28.8 | 1,033 (538%) |
| SQLite 2 × 4 × 5 | 40 | 1.75 | 3 (8%) |
| SQLite 4 × 4 × 5 | 80 | 2.51 | 23 (29%) |

Nothing was lost, but optimistic locking without backoff degrades sharply:
with 64 writers on one thread, a turn needs about 29 save attempts. A real
chat thread rarely has more than one writer, so this matters mainly for
bots or fan-in. Throughput on the hot thread fell from about 26 turns/s
with 4 writers to 4.7 turns/s with 64.

### 6.2 Routing properties and explicit placement (section 3)

| Test | Result |
|---|---|
| Deterministic: same router twice, a fresh router, a 50-entry memo with evictions (400 conversations) | pass |
| `thread_id` does not change decisions (200 conversations) | pass |
| Writes to other threads in the same store do not change a thread's decisions (both stores) | pass |
| Case, punctuation, whitespace, NFD: no decision changes (150 conversations × 6 transforms) | pass |
| `reply_to` the root, the middle, another topic's leaf, the active leaf → FORK / FORK / SWITCH / CONTINUE, FIRM, explicit, right history (both stores) | pass |
| `reply_to` a missing id, a user id, another thread's id, a malformed id → `ValueError`, nothing written | pass |
| `new_topic=True`; `reply_to` + `new_topic` together → `reply_to` wins, silently | pass (documented) |
| `message_id` reused with another prompt, or an assistant id → `ValueError`; same prompt → replay | pass |
| Malformed ids (129 characters, spaces, Unicode, `/`, `..`, `<script>`, newline) refused | pass |
| `thread_id=""` refused | **xfail (BUG-3)**: falls back to `"default"` |
| 12 text shapes routed, recorded and returned byte-exact (both stores) | pass |
| Blank prompt recorded | **xfail (BUG-1)** |
| NUL character handled the same on both stores | **xfail (BUG-2)** |

### 6.3 Viewer under hostile data (section 5)

17 payloads (script tags, `onerror`/`onload`, attribute breakouts,
`</script>`, `<!--<script>`, `javascript:` URLs, `srcdoc`, template
injection, U+2028/2029, CSS hiding). They were stored as prompts and
answers, shown in headless Chromium, and every node was clicked. A payload
that ran would set `window.__xss` or open a dialog.

| Test | Result |
|---|---|
| Live viewer (SQLite, and Postgres with a thread filter) | pass: nothing ran, no element or handler injected, text shown verbatim |
| `/api/tree` returns hostile text as JSON strings (`application/json`) | pass (both stores) |
| Static export renders at all | **xfail (BUG-8)**: blank page for any data |
| Static export with hostile text (data block moved before the script, as a BUG-8 fix would) | pass without `<!--<script>`; **xfail (BUG-7)** with it |
| Static export's inlined JSON survives an HTML5 parser (html5lib) | pass; **xfail (BUG-7)** with `<!--<script>` |
| ETag: stable without writes; new after each of 25 writes; equal on two app instances; 16 pollers + a writer → no errors, all converge | pass (both stores) |
| Postgres thread filter: 20 probes (hidden ids, case, `%00`, repeated or comma-joined `thread`, SQL quotes, `*`, empty) | pass: 404 and no hidden text |

## 7. Performance (plan section 6)

A single thread built from real QReCC turns (topics of 7 turns). The LLM is
stubbed to fail instantly. Times are warm p50 / p95 in ms; "cold" is the
first `route()` in a fresh process for that thread.

| Turns in thread | SQLite route p50 / p95 | cold | SQLite record p50 / p95 | Postgres route p50 / p95 | cold | Postgres record p50 / p95 |
|--:|---|--:|---|---|--:|---|
| 1 | 8.7 / 19.3 | 14 | 3.0 / 4.0 | 9.9 / 20.6 | 12 | 6.7 / 7.9 |
| 100 | 19.1 / 41.1 | 74 | 7.6 / 8.3 | 22.0 / 38.5 | 78 | 12.9 / 14.3 |
| 1,000 | 77.8 / 209 | 439 | 138 / 266 | 90.9 / 221 | 449 | 161 / 298 |
| 5,000 | 570 / 733 | 2,327 | **4,202 / 4,391** | 597 / 734 | 2,733 | **4,298 / 4,767** |

- **`route()` grows about linearly with thread size.** Every call loads and
  rebuilds the whole thread.
- **`record()` grows about quadratically:** 30× slower for 5× the turns. A
  profile of one 5,000-turn record shows 99% of the time in
  `refresh_stickers`, which recomputes `sticker_text` for all 715 topics on
  every save (BUG-9). Fixed: 461 ms at 5,000 turns (section 11).

**Throughput** (one process, one `BranchingChat`, K threads in parallel, 20
turns each):

| K | SQLite turns/s | Postgres turns/s |
|--:|--:|--:|
| 1 | 69.9 | 50.6 |
| 10 | 58.9 | 49.8 |
| 100 | 61.7 | 58.3 |

Throughput is flat in K: one process is CPU-bound (routing runs in executor
threads under the GIL). Scaling needs more processes, which section 6.1
shows is safe.

**Viewer:**

| Data | `/api/tree` p50 | Body | Unchanged poll |
|---|--:|--:|--:|
| 1,000 threads × 10 turns, SQLite (no filter) | 624 ms | 7.3 MB | 8 ms (304) |
| 1,000 threads × 10 turns, Postgres (1,000-thread filter) | 1,718 ms | 7.3 MB | 11 ms (304) |
| one 5,000-turn thread, SQLite / Postgres | 69 / 81 ms | 3.6 MB | — |

The ETag keeps idle polling cheap, but every change reloads every shown
thread in full.

**Memory** (SQLite, 100,000 turns via `add_message`, 2,000 threads × 50,
16 at a time):

| Turns | 5K | 10K | 15K | 25K | 50K | 75K | 100K |
|---|--:|--:|--:|--:|--:|--:|--:|
| RSS MB | 284.7 | 343.1 | 350.9 | 353.4 | 358.8 | 360.6 | 361.9 |
| Router memo entries | 14,895 | 19,800 | 20,000 | 20,000 | 20,000 | 20,000 | 20,000 |

Memory is flat. The memo reaches its cap (2 × `memo_size` = 20,000) by
about 15K turns and stays there. After that, RSS grows 11 MB over 85K
turns (0.13 KB per turn), which is consistent with allocator noise rather
than retained turns. The "nothing kept in memory" claim holds. The run took
35.6 min, about 47 turns/s, including SQLite I/O.

## 8. Coverage against the plan

| Plan item | Status |
|---|---|
| §1 datasets: TopiOCQA, QReCC, MultiWOZ, oasst2 | done, pinned and checksummed |
| §1 IRC, TIAGE, LMSYS | not run (default selection) |
| §1 hand audit of 100 disagreements per dataset | samples of 100 written; 20 per set audited, **by Claude, not a human** |
| §2 confusion matrix, context loss, NEW/FORK P/R, SWITCH by detour, FIRM/TENT, bootstrap CIs | done |
| §2 teacher-forced and free-running | done |
| §2 rules + LLM check | done on every set, section 12 |
| §3 hard inputs, explicit placement, metamorphic | done |
| §4 property tests, differential, concurrency, fault injection | done |
| §4 "Postgres stopped" | simulated with `pg_terminate_backend` and an unreachable port; stopping the compose service is not possible from inside the dev container |
| §5 escaping, ETag, thread filter, size | done |
| §6 latency, throughput, memory | done; thresholds not gated yet (plan: set after the first run) |
| §7 make targets, pinned data, seeds, report | done (`make test-plan`) |
| §7 saving failing Hypothesis cases as regression tests | none failed; `derandomize=True` keeps runs reproducible |

## 9. Bugs found

None loses or corrupts stored data. All nine are fixed; see section 11 for
how, and for the tests that now check them. The table below is the state
found on 2026-12-04.

| Id | Severity | Bug | Reproduce | Suggested fix |
|---|---|---|---|---|
| BUG-8 | High | `export_viewer_html()` / `render_static_html()` renders an empty page for any thread. The data `<script>` is inserted before `</body>`, after the page script, which runs first, finds no `#snapshot`, falls back to live mode and fetches `api/tree` (fails on `file://`). The existing unit test only checks the HTML string. | `test_viewer_hostile.py::test_static_export_renders` | put the data block before the page script, or run the script on `DOMContentLoaded` |
| BUG-1 | Medium | A blank prompt (`""`, spaces, newlines, U+3000) cannot be recorded: `IndexError` in `sticker_text` (`''.splitlines()[0]`). Fails before writing; the thread stays usable. | `test_routing_properties.py::test_blank_prompt_is_recorded` | guard empty lines in `sticker_text`, or reject blank prompts with a `ValueError` in `route()` |
| BUG-3 | Medium | `thread_id=""` (and `message_id=""`) are treated as "not given" (`thread_id or self.thread_id`). An app passing an empty session id writes every such user into the shared `"default"` thread. | `test_empty_thread_id_writes_nothing` (renamed with the fix) | test `is None`, then `check_id` (refuses `""`) |
| BUG-4 | Medium | The LLM check's parser upper-cases the answer, then takes the first standalone letter, so the article "a" is option **A** ("It is a new topic." → A; "I think this is a follow-up." → A). The LLM then overrides the rules with that. | `test_prose_answer_is_not_read_as_an_option_letter` | match letters case-sensitively, prefer a whole-answer match (`^\s*([A-Z])\W*$`), treat prose as unparseable |
| BUG-6 | Medium | After Postgres closes idle connections (restart, failover, PgBouncer or cloud idle timeout), the next call on each pooled connection fails with `AdminShutdown` (4 of 4 here). No data is lost. | `test_faults.py::test_first_call_after_connection_loss_succeeds` | `AsyncConnectionPool(..., check=AsyncConnectionPool.check_connection)` |
| BUG-9 | Medium (perf) | `record()` recomputes every topic's sticker and rewrites all sticker rows on every save; 4.2 s per record at 5,000 turns (715 topics). | `tools/stress_perf.py` latency rows | refresh only the touched topic's sticker; upsert one row |
| BUG-2 | Low | A NUL character (`\x00`) is stored by SQLite but rejected by Postgres (`DataError`), so behaviour differs by store. | `test_nul_character_is_handled_the_same_on_every_store` | reject (or strip) NUL in `route()`/`record()` for every store |
| BUG-5 | Low | Several processes opening a *fresh* SQLite file at once: "database is locked" from `PRAGMA journal_mode=WAL` (the busy timeout does not apply). Once only; a retry works. | `test_processes_starting_together_on_a_fresh_sqlite_file` | retry the WAL pragma on `SQLITE_BUSY`, or set WAL inside `BEGIN IMMEDIATE` creation |
| BUG-7 | Low | Any message containing `<!--` then `<script>` puts the HTML parser in the "script data double escaped" state; the inlined JSON swallows the rest of the static export. No script runs. | `test_static_export_*[with <!--<script>]` | escape `<` as `<` in the inlined JSON (also covers `</script>`) |

**Routing weaknesses.** These are not bugs, but they are measured and should
be recorded:

- **W-1: bare wh-questions are FIRM NEW 100% of the time** (section 5.1). One
  fix: treat a message with no content terms that is a bare interrogative
  as a reference cue (attach, TENTATIVE).
- **W-2: a bare return cue lowers context retention after a detour** from
  about 50% to 20–25%.
- **W-3: FORK is never predicted on real forks (oasst2).** 83% still keep
  context by continuing under the sibling.
- **W-4: on MultiWOZ, a request in a new domain is attached to the current
  domain 69% of the time** (NEW recall 63%). Some of those are defensible,
  because the request cites the other domain (section 4.4).

**Smaller observations:**

- Neither store orders sticker rows (no `ORDER BY`), so snapshot order is
  not deterministic. It is harmless, because stickers are keyed by root on
  load.
- `reply_to` and `new_topic` given together: `reply_to` wins without a
  warning.
- `record()` retries conflicts immediately, with no backoff (section 6.1).
- The 30 s `PoolTimeout` on an unreachable server is psycopg_pool's default
  and is not configurable through `BranchingChat`.

## 10. Files added

| Path | What |
|---|---|
| `tools/build_eval_datasets.py` | pinned downloads and converters for the four datasets |
| `eval/real.py` | section 2 evaluator (two modes, CIs, confusion, slices, audit samples) |
| `eval/adversarial.py` | section 3 rates |
| `tests/stress/` | sections 3–5 pass/fail suite (`stress_helpers.py`, 7 test modules) |
| `tools/stress_perf.py` | section 6 measurements |
| `tools/llm_stability.py` | section 12.1: end-to-end checks with the real model |
| `eval/real.py --llm` | section 12.2: routing quality with the LLM check |
| `makefile` | `datasets`, `eval-real`, `adversarial`, `stress`, `perf`, `test-plan` |
| `pyproject.toml` | `stress` marker excluded by default; dev deps `hypothesis`, `playwright`, `html5lib` |
| `.gitignore` | `eval/scenarios-real/`, `eval/results/` |

## 11. Fixes (2026-12-05)

The routing rules (`router.py`, the cue lists, thresholds and the `FIRM` /
`TENTATIVE` split) were **not** changed: `make eval` still matches
`eval/baseline.json`, and the routing tables above still hold. The
weaknesses W-1 to W-4 are accepted and listed in the README's Limitations
section.

| Id | Fix | File |
|---|---|---|
| BUG-1 | A blank message gives an empty "last line" in its sticker instead of `IndexError`. Blank prompts are stored like any other. | `router/sticker.py` |
| BUG-2 | A NUL character raises `ValueError` on every store. A prompt is refused in `route()`, before routing or any LLM call; an answer is refused in `record()`, before anything is written. | `turn.py` (`check_text`), `chat.py` |
| BUG-3 | Only `None` means "use the default thread" (or "make a new message id"). `""` is checked like any id and refused. | `chat.py` |
| BUG-4 | The answer parser no longer upper-cases prose. A bare letter in any case ("b", "**B**", "(C).") is read; in prose only capital letters count, and "A" or "I" followed by a lower-case word is skipped. "It is a new topic." has no letter, so the rules' placement stays. | `router/judge.py` |
| BUG-5 | `PRAGMA journal_mode=WAL` is retried with backoff (up to 30 s, the busy timeout) while the file is locked. | `stores/sqlite.py` |
| BUG-6 | The Postgres pool checks each connection on checkout (`check=AsyncConnectionPool.check_connection`) and replaces dead ones. Costs one round trip per checkout. | `stores/postgres.py` |
| BUG-7 | The inlined JSON writes `<`, `>` and `&` as `\u003c`, `\u003e`, `\u0026`, so no message text can end or re-enter the script block. | `viewer/core.py` |
| BUG-8 | The data block is placed before the page script. | `viewer/core.py` |
| BUG-9 | `refresh_stickers` counts how many topics contain each word once per save, instead of rebuilding every other topic's word set for each topic. The output is identical (checked on 143 real topics); the cost goes from topics² to the number of words. | `tree.py`, `router/text.py`, `router/sticker.py` |

**Tests.** Every `xfail` became a normal test of the fixed behaviour.

- The two tests that documented the old behaviour now assert the new one:
  `test_empty_thread_id_writes_nothing` and
  `test_blank_prompt_on_an_empty_thread`.
- `test_idle_pool_connections_dropped` now requires 0 failed calls.
- The Hypothesis state machine now generates blank prompts too.
- The SQLite concurrency test no longer pre-creates the file.
- The static-export tests no longer move the data block themselves, and
  they include `<!--<script>`.
- New: `test_option_letters_are_still_read`, which covers 14 answer forms.
- `test_export_viewer_html` checks the new escape and the block order.

**Results after the fixes:**

- `make test`: 200 passed.
- `make eval`: matches the baseline.
- `make stress`: 151 passed, 0 xfailed, 0 failed (16.5 min). The first run
  had 2 failures in `test_differential.py`: the fake LLM check's measured
  `latency_ms` was 1 ms on one store and 0 ms on the other. That field is
  wall-clock time, not stored data, so the comparison now ignores it, as it
  already ignored `created_at`. The 5 differential tests then passed.

**`record()` latency after BUG-9** (same harness as section 7, p50 / p95 ms):

| Turns in thread | SQLite before | SQLite after | Postgres before | Postgres after |
|--:|--:|--:|--:|--:|
| 1 | 3.0 / 4.0 | 3.5 / 5.6 | 6.7 / 7.9 | 7.3 / 9.9 |
| 100 | 7.6 / 8.3 | 6.3 / 8.0 | 12.9 / 14.3 | 12.7 / 15.4 |
| 1,000 | 138 / 266 | 33 / 161 | 161 / 298 | 53 / 205 |
| 5,000 | 4,202 / 4,391 | **461 / 551** | 4,298 / 4,767 | **508 / 643** |

At 5,000 turns `record()` is about 9× faster and now grows like `route()`
(615 / 679 ms p50), roughly linearly: the whole thread is still read and
rebuilt on every call. That cost is documented as a limitation, not fixed.

## 12. Rules + LLM (2026-12-05)

The same datasets and checks, with the LLM check on, as the product runs
it. Model: `gpt-5.4-mini` on an Azure OpenAI-compatible endpoint, through
branchy's own `LiteLLMClient` at its defaults (temperature 0,
`JUDGE_TIMEOUT_S` = 10 s). 7,523 distinct LLM checks were made.

Reproduce (needs `LLM_MODEL`, `LLM_API_KEY`, `LLM_API_BASE`):

```bash
python eval/real.py --llm          # routing quality; answers cached in eval/results/llm-cache.json
python tools/llm_stability.py      # end-to-end checks through BranchingChat
```

### 12.1 Stability: 21 of 21 checks pass

| Part | What ran | Result |
|---|---|---|
| Live traffic, SQLite and Postgres | 160 real conversations each (QReCC interleaved, MultiWOZ, TopiOCQA detours, oasst2), 16 at a time, `route()` + `record()`: 1,653 turns, 475 LLM checks per store | no exception; every turn stored once; every tree well formed; 0 failed checks |
| Real replies | 90 `add_message()` calls, the model writing every reply | no exception; 90 of 90 non-empty and stored; p50 1.2 s, p95 2.2 s per call |
| 12 writers on one thread, SQLite and Postgres | 4 processes × 3 tasks, an LLM check between `route()` and `record()` | none lost or duplicated (48 of 48) |
| Wrong API key, unreachable endpoint, timeout | real litellm errors, no stubs | `route()` keeps the rules' placement and records the error; `add_message()` raises and stores nothing |
| Burst | 200 `route()` calls at once, each needing a check | all returned in 4.1 s; 200 of 200 checked; no error |

**Latency of one check:**

- **Typical:** p50 0.7–1.0 s, p95 1.1–2.2 s.
- **Tail:** p99 up to 4.9 s, and the slowest was 9.8 s, close to the 10 s
  timeout. No check timed out.
- **Messages that need no check** are unaffected: `route()` p50 32–37 ms.

**Writers on one thread:**

- **Almost every save is stale:** 45–46 of 48 saves, because the thread
  moved during the LLM call.
- **`record()` sometimes gave up:** it raised `StoreConflict` after 5
  conflicts 2 times on SQLite and 12 times on Postgres. The test's retry of
  `record()` then saved every turn.

An app that lets several writers share one thread must retry `record()`, as
its docstring says.

**Failures seen during the 14.5-minute quality run, which ran 16 checks at a
time:**

- **Rate limiting:** 697 of 7,523 first attempts (9.3%) failed with
  `RateLimitError`, which is the endpoint's quota. The product does not
  retry. It quietly keeps the rules' placement for those turns, so under
  sustained load about 1 check in 11 does nothing. The eval retried them, so
  the accuracy below reflects the model.
- **Azure content filter:** 7 prompts were refused with `BadRequestError`,
  for example "what was the main aim of this plot?". For routing this is
  harmless, because the rules are kept. A reply to such a message would be
  refused too, so `add_message()` raises.
- **Unreadable answers: none.** Every answer was a single letter (A 78%,
  B 14%, N 6%, C 2%).

### 12.2 Routing quality: rules vs rules + LLM

Exact parent, %. Teacher-forced (tf) routes each turn on the gold tree;
free-running routes on branchy's own tree, as in a deployment.

| Set | tf rules | tf + LLM | free rules | free + LLM | free context loss, rules → + LLM |
|---|--:|--:|--:|--:|---|
| topiocqa/chains | 95.8 | 95.7 | 93.6 | **92.1** | 7.0 → 8.6 |
| qrecc/chains | 94.3 | 94.9 | 91.6 | 92.0 | 9.9 → 9.4 |
| topiocqa/interleaved | 80.8 | 85.5 | 73.7 | 75.3 | 17.0 → **20.7** |
| topiocqa/detours | 82.5 | 85.7 | 75.5 | 76.7 | 15.6 → **19.4** |
| qrecc/interleaved | 83.2 | 86.0 | 77.7 | 80.3 | 14.6 → 15.4 |
| qrecc/detours | 83.8 | 86.2 | 78.9 | 80.7 | 14.2 → 15.8 |
| multiwoz/domains | 74.3 | 77.8 | 78.5 | 81.2 | 16.1 → 14.1 |
| oasst2/trees | 89.3 | 89.7 | 89.2 | 89.4 | 15.0 → 14.4 |
| oasst2/forky | 55.9 | 56.9 | 57.5 | 58.9 | 20.6 → 16.7 |

- **The LLM raises exact-parent accuracy on 8 of 9 sets:**
  - teacher-forced: by up to 4.8 points;
  - free-running: by up to 2.8 points;
  - the exception is single-topic TopiOCQA in free-running mode, which
    drops 1.5 points.
- **The FIRM cases (README Limitations) are unchanged, as expected.**
- **In free-running mode, context loss gets worse on 5 of 9 sets.** It is
  up to 3.8 points worse on interleaved TopiOCQA. The LLM's harmful
  overrides are mostly:
  - a NEW topic chosen for a follow-up that needed context;
  - a SWITCH to the wrong branch.
- **The wrong switches grow in free-running mode.** Once the rules have
  made a mistake, the thread has extra branches, and the LLM picks a wrong
  one.

**By kind of uncertainty** (all sets; overrides that fixed or broke a
placement):

| Kind | Checks | tf fixed / broke | free fixed / broke | Free net |
|---|--:|---|---|--:|
| `margin` | 1,144 | 313 / 51 | 287 / 52 | **+235** |
| `band` | 469 | 93 / 20 | 79 / 15 | **+64** |
| `reference` | 4,716 | 411 / 266 | 278 / 404 | **−126** |

`reference` checks are 74% of all LLM calls. In free-running use they do
net harm.

**Recommendation, not applied:** check only `band` and `margin`:

```python
chat.judge = RoutingJudge(kinds=("band", "margin"), model_name=model)
```

Expected effects:
- about 74% fewer LLM calls;
- the 404 harmful `reference` overrides are avoided.

Before changing the default, measure it free-running with
`eval/real.py --llm`. `BranchingChat` has no constructor option for this
today, which is why the example above replaces `chat.judge`.
