# branchy-chat

[![PyPI](https://img.shields.io/pypi/v/branchy-chat)](https://pypi.org/project/branchy-chat/)
[![Python](https://img.shields.io/pypi/pyversions/branchy-chat)](https://pypi.org/project/branchy-chat/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/saibhaskerraju/branchy/blob/master/LICENSE)

Conversation memory as a tree for LLM chat. Before each reply, branchy decides
where the new message belongs (the current branch, an earlier answer, or a new
topic) and sends the LLM only that branch's history.

- Rule-based routing, no model call; only uncertain placements are checked by your LLM.
- Any LLM through [LiteLLM](https://docs.litellm.ai/), and any agent SDK through `route()`/`record()`.
- Async only. Stored in SQLite, or PostgreSQL for several app instances.
- A live HTML viewer of every conversation.

## Install

```bash
pip install branchy-chat
pip install "branchy-chat[postgres]"   # for PostgreSQL
```

Python 3.12+. Routing data is bundled; routing needs no network.

## Quick start

```python
import asyncio
from branchy import BranchingChat

async def main():
    async with BranchingChat(model="gpt-4o-mini", api_key="<your key>") as chat:
        turn = await chat.add_message("How do I build an index in Postgres?")
        print(turn.answer, await chat.describe(turn))   # ★ new topic

asyncio.run(main())
```

`model` is any LiteLLM model string; set `api_base` for a proxy, Ollama or vLLM.

## With your own agent or SDK

```python
turn = await chat.route(prompt, thread_id=conversation_id, message_id=request_id)
answer = await my_agent(turn.messages)   # the routed history plus the prompt
turn = await chat.record(turn, answer)
```

- `route()` writes nothing; `record()` saves the turn.
- Create one `BranchingChat` per app, inside its event loop (for example a FastAPI lifespan).
- Retrying with the same `message_id` is safe: the stored turn is returned.
- If another turn was saved in between, `record()` keeps the placement and marks it `stale`.
- Ids must match `^[A-Za-z0-9._:-]{1,128}$`.

## Routing

| Action | Effect |
|---|---|
| `CONTINUE` | grows the current branch |
| `SWITCH` | resumes another topic or branch |
| `FORK` | branches off an earlier answer |
| `NEW` | starts a new topic |

- Placements are `FIRM` or `TENTATIVE`. Only `TENTATIVE` ones are checked by your LLM.
- To place a message yourself, pass `reply_to=await chat.message_id("A1")` or `new_topic=True`.
- To see why a message went where it did, use `await chat.explain(turn)`.
- Accuracy: 94–96% on single-topic conversations, 81% when two topics interleave ([eval](https://github.com/saibhaskerraju/branchy/blob/master/eval/README.md)).

## Storage

```python
BranchingChat(model="...")                                    # SQLite
BranchingChat(model="...", postgres_url="postgresql://...")   # PostgreSQL
```

| | SQLite (default) | PostgreSQL |
|---|---|---|
| Where | `.branchy/branchy.sqlite3` under the working directory | your database, schema `branchy` |
| Setup | none | none; tables are created on first use |
| Use for | one machine | several instances or autoscaling |

- Nothing is kept in memory. Every call reads the database, so any instance can serve any thread.
- On Windows, PostgreSQL needs `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)`; branchy raises a clear error otherwise.

## Viewer

A live HTML view of each conversation's tree. Pick one way to serve it:

**Standalone** (scripts and console apps): its own small server.

```python
async with BranchingChat(model="...", viewer=True) as chat:   # starts here
    print(chat.viewer_url)                                    # http://127.0.0.1:8787
    ...                                                       # stops when the block ends
```

**Inside FastAPI** (or any ASGI app): mount it where you create the chat.

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from branchy import BranchingChat

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with BranchingChat(model="...") as chat:
        app.mount("/branchy", chat.viewer_app())   # open http://<your app>/branchy/
        yield

app = FastAPI(lifespan=lifespan)
```

**From a shell**, reading the app's database:

```bash
python -m branchy.viewer                                   # the app's SQLite file, run from the app's folder
python -m branchy.viewer --store postgresql://... --thread support-42
```

- On PostgreSQL, name the threads to show:
  - `viewer_threads=[...]` for the standalone server;
  - `viewer_app(threads=[...])` for the mount;
  - `--thread` (repeatable) on the command line.
- Under a web server (uvicorn, gunicorn, ...), `viewer=True` stays off: mount `viewer_app()` instead.
- A busy port falls back to a free one. `chat.viewer_url` shows the real address.
- Inside a container, pass `viewer_host="0.0.0.0"`.
- The page refreshes every 2 s, and only reloads when the data changed.
- The viewer has no authentication. `BRANCHY_VIEWER_DISABLE=1` turns it off everywhere.

## Limitations

These numbers come from the routing rules alone (no LLM check), measured on
real conversations from TopiOCQA, QReCC, MultiWOZ 2.2 and oasst2
([report](https://github.com/saibhaskerraju/branchy/blob/master/REPORT.md)).
The LLM check reviews only `TENTATIVE` placements. The cases marked `FIRM`
below never reach it, so enabling the LLM does not change them.

**Conversations branchy places poorly.** Each workaround places the message
explicitly.

| Conversation | What happens | Workaround |
|---|---|---|
| A bare question word as the whole message: "why?", "how?", "what?", "when?", "who?", "where?" | Starts a new topic every time (300 of 300), `FIRM`, so the reply gets no history. "how come?" does the same 80% of the time. Longer forms ("why is that?", "how so?", "tell me more") continue as expected. | `reply_to=` the previous answer |
| Returning to a topic after unrelated messages | The earlier topic's history is kept 45–53% of the time. A bare cue ("Going back to the earlier question, …") lowers this to 20–25%. Naming the topic ("Back to Dunkirk: …") raises it to 73–80%. | `reply_to=`, or name the topic |
| Two topics interleaved in one thread | 81–84% of messages get the right parent, against 94–96% for a single topic. | one `thread_id` per conversation |
| Interleaved topics that share words ("Homer Simpson" and "Bart Simpson") | 75% get the right parent; only 41% of switches between the two topics are placed right. | `reply_to=` |
| Task dialogues that move between domains (hotel, then taxi, then restaurant) | 74% get the right parent. A request in a new domain usually stays attached to the current one. | `new_topic=True` |
| Branching off an earlier answer | The router did not fork once in 635 messages from real branching conversations (oasst2); 56% got the right parent. | `reply_to=` to fork |
| A message containing "new question", "new topic" or "start a new topic", even inside pasted text | Starts a new topic, `FIRM`. | `reply_to=` |
| Follow-ups in another language, stack traces, very long pastes (10K tokens) | Start a new topic, `FIRM`. The cue phrases are English only. | `reply_to=` |

**Input**

- `thread_id` and `message_id` must match `^[A-Za-z0-9._:-]{1,128}$`. An
  empty string raises `ValueError`; it is not replaced by the default thread.
- A NUL character (`\x00`) in a prompt or answer raises `ValueError` on
  every store, because PostgreSQL cannot store it.
- One reply per message.

**Speed and scale**

- Every call reads and rebuilds the whole thread, so time grows with the
  thread's length. Measured p50 times, SQLite to PostgreSQL:

  | Turns in thread | `route()` | `record()` |
  |--:|--:|--:|
  | 1,000 | 85–92 ms | 33–53 ms |
  | 5,000 | 615–680 ms | 460–510 ms |

- Routing is CPU-bound: one process handles about 50–70 turns per second,
  however many threads run at once. Add processes to scale.
- Each `TENTATIVE` placement adds one LLM call (about 1 s). On the datasets
  above, 17–37% of messages were `TENTATIVE`. If the call fails or times
  out, the rules' placement is kept.
- When several writers save to the same thread at once, `record()` retries
  a version conflict 5 times, then raises `StoreConflict`. Calling
  `record()` again with the same `Turn` is safe.
- The viewer reloads every shown thread in full when anything changes. With
  1,000 threads of 10 turns, one refresh is a 7 MB response that takes 0.6 s
  on SQLite and 1.7 s on PostgreSQL.

## API

- `BranchingChat(*, model, api_key, api_base, router_config, system_prompt, postgres_url=None, thread_id="default", memo_size=10_000, viewer=False, viewer_policy="auto", viewer_threads=None, viewer_host, viewer_port=8787, viewer_refresh_seconds=2)`
  - `route`, `record`, `add_message`;
  - `show_tree`, `show_subtree`, `describe`, `explain`, `message_id`;
  - `viewer_app`, `start_viewer`, `stop_viewer`, `export_viewer_html`, `aclose`.
- `Turn` fields: `thread_id`, `message_id`, `prompt`, `decision`, `history`, `messages`, `base_version`, `replayed`, `answer`.
- `RoutingDecision` fields: `action`, `target_message_id`, `confidence`, `decided_by`, `stale`, `reclassified_from`, plus scores.
- Also: `ConversationTree`, `ThreadRouter` (rules only, synchronous), `RouterConfig`, `StoreConflict`.

Design records: [ADR 0001–0005](https://github.com/saibhaskerraju/branchy/tree/master/decisions/), and the [0005 design](https://github.com/saibhaskerraju/branchy/blob/master/docs/designs/0005-async-route-record-postgres.md).

## Development

```bash
uv sync
uv run pytest                                              # add BRANCHY_TEST_POSTGRES_DSN=... for PostgreSQL
python eval/summary.py --check-baseline eval/baseline.json # routing accuracy gate
```

In the dev container, `compose.yml` runs PostgreSQL. Then:
- `make test` runs everything;
- `make test-postgres` runs only the PostgreSQL tests;
- `make test-no-postgres` skips them.

See [`CHANGELOG.md`](https://github.com/saibhaskerraju/branchy/blob/master/CHANGELOG.md) and [`docs/ideas/`](https://github.com/saibhaskerraju/branchy/tree/master/docs/ideas/).

## License

[Apache 2.0](https://github.com/saibhaskerraju/branchy/blob/master/LICENSE). Copyright 2026 Bhasker Raju. Redistributions must keep the
attribution notices in [`NOTICE`](https://github.com/saibhaskerraju/branchy/blob/master/NOTICE).

Credits: [potion-base-8M](https://huggingface.co/minishlab/potion-base-8M) embeddings (MinishLab, MIT);
background statistics from [WildChat-1M](https://huggingface.co/datasets/allenai/WildChat-1M) (AI2, ODC-BY)
and [oasst2](https://huggingface.co/datasets/OpenAssistant/oasst2) (Apache 2.0); no prompt text included.
