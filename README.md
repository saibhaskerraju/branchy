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

## Why branchy

A chat app has to choose which history to send with each new message. The
usual choices break down when a long conversation changes topic:

| Approach | What goes wrong |
|---|---|
| Send the whole conversation | The prompt grows with every message: more tokens, slower replies, and unrelated topics mixed into the answer. |
| Send the last N messages | The context is lost as soon as the user returns to an earlier topic. |
| **branchy** | Sends only the branch the new message belongs to. |

- **Fast and cheap.** Rules place a message in about 35 ms (p50). The LLM
  is asked only when the rules are unsure: 17–37% of messages in tests.
- **Accurate on ordinary conversations.** 94–96% of messages get the right
  parent in single-topic chats, and 81–84% with two interleaved topics
  (see [Limitations](#limitations)).
- **Safe.** If the LLM check fails, the rules' placement is kept. No stored
  message was lost through crashes, dropped database connections or
  concurrent writers.
- **Correctable and explainable.** `reply_to=` and `new_topic=` override
  any placement. `explain()` says why a message went where it did, and the
  viewer shows the tree.

Use it for long, multi-topic chats such as assistants, support and
research. For short single-topic chats, sending the whole conversation is
simpler.

## How it works: seven messages, one tree

One conversation that mixes two topics, in the order a person might really
write it. In each picture, **blue** is the history the LLM receives for the new
message, **orange** is the new message and its reply, and **grey** is stored but
not sent. `U<n>` is the n-th user message and `A<n>` its reply. The pictures
are drawn from the real router's decisions (`make diagrams`); still versions
are next to them in [docs/images](https://github.com/saibhaskerraju/branchy/tree/master/docs/images/).

![Turn 1, NEW: "How do I deploy my FastAPI app with Docker?" starts the Docker topic. No history is sent.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-1-animated.svg)

![Turn 2, CONTINUE: "How do I add a healthcheck to the container?" continues under A1. The LLM receives U1 and A1.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-2-animated.svg)

![Turn 3, NEW: "Unrelated: can you suggest a 3-day beginner workout plan?" starts a second topic. No history is sent, where a flat transcript would send the 4 Docker messages.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-3-animated.svg)

![Turn 4, SWITCH: "What port should uvicorn listen on inside the container?" returns to the Docker branch under A2. The LLM receives U1, A1, U2 and A2; the workout plan is left out.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-4-animated.svg)

![Turn 5, FORK, TENTATIVE: "Going back to the .dockerignore, should I also exclude tests and the .env file?" branches off A1. The rules are unsure, so the LLM is asked; it also picks A1. The LLM receives U1 and A1; the healthcheck, the port and the workout plan are left out.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-5-animated.svg)

![Turn 6, CONTINUE with reply_to=A5: a bare "why?" would start a new topic, so the app places it under A5 itself. The LLM receives U1, A1, U5 and A5.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-6-animated.svg)

![Turn 7, SWITCH: "Back to the workout plan: how long should each session be on day 1?" returns to the workout topic under A3. The LLM receives U3 and A3, 2 of the 12 stored messages.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-7-animated.svg)

| Turn | Message | Placement | Decided by | History sent by branchy | A flat transcript sends |
|---|---|---|---|---|---|
| 1 | How do I deploy my FastAPI app with Docker? | new topic | rules (`FIRM`) | none | none |
| 2 | How do I add a healthcheck to the container? | continue under A1 | rules (`FIRM`) | 2 messages | 2 messages |
| 3 | Unrelated: can you suggest a 3-day beginner workout plan? | new topic | rules (`FIRM`) | none | 4 messages |
| 4 | What port should uvicorn listen on inside the container? | switch to A2 | rules (`FIRM`) | 4 messages | 6 messages |
| 5 | Going back to the .dockerignore, should I also exclude tests and the .env file? | fork under A1 | rules (`TENTATIVE`), confirmed by the LLM | 2 messages | 8 messages |
| 6 | why? | continue under A5 | you (`reply_to=`) | 4 messages | 10 messages |
| 7 | Back to the workout plan: how long should each session be on day 1? | switch to A3 | rules (`FIRM`) | 2 messages | 12 messages |

What this shows:

- **Topics stay separate.** The workout question gets no Docker history, and
  the Docker questions never see the workout plan.
- **You can come back to a topic.** Turns 4 and 7 pick a topic up where it
  left off.
- **Detours are dropped.** Turn 5 goes back to the first answer and leaves out
  the healthcheck and port discussion.
- **The LLM is asked only when the rules are unsure.** Turn 5 is the only
  `TENTATIVE` placement; the other turns cost no model call.
- **You have the last word.** A bare "why?" has nothing to match, so the app
  places it with `reply_to=` (turn 6).
- **Long conversations stay small.** Over the seven turns branchy sends 14
  history messages (2,461 characters) where a flat transcript sends 42 (6,678
  characters): 63% fewer characters.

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

Measured on real conversations from TopiOCQA, QReCC, MultiWOZ 2.2 and oasst2
([report](https://github.com/saibhaskerraju/branchy/blob/master/REPORT.md)).
Routing numbers are for the rules alone. Turning on the LLM check
(gpt-5.4-mini) changed exact-parent accuracy by −1.5 to +2.8 points, with
branchy building its own tree as in production. The check never changes
`FIRM` placements.

**Conversations branchy places poorly**

| Conversation | What happens | Workaround |
|---|---|---|
| The whole message is "why?", "how?", "what?", "when?", "who?" or "where?" | New topic, `FIRM`, every time (300 of 300): the reply gets no history. "how come?": 80%. Longer forms ("why is that?", "tell me more") continue. | `reply_to=` |
| Returning to a topic after unrelated messages | Its history is kept 45–53% of the time; 20–25% after a bare cue ("Going back to the earlier question, …"); 73–80% when the topic is named ("Back to Dunkirk: …"). | `reply_to=`, or name the topic |
| Two topics interleaved in one thread | 81–84% right parent (94–96% for one topic). Topics that share words ("Homer Simpson", "Bart Simpson"): 75%. | one `thread_id` per conversation |
| Task dialogues that change domain (hotel → taxi → restaurant) | 74% right parent. A request in a new domain usually stays in the current one. | `new_topic=True` |
| Branching off an earlier answer | The router never forked on its own (0 of 635 messages from real branching conversations); 56% right parent. | `reply_to=` |
| "new question", "new topic" or "start a new topic" anywhere in the message, even pasted text | New topic, `FIRM`. | `reply_to=` |
| Non-English follow-ups, stack traces, pastes of 10K tokens | New topic, `FIRM` (cue phrases are English only). | `reply_to=` |

**Input**

- `thread_id` and `message_id` must match `^[A-Za-z0-9._:-]{1,128}$`. An
  empty string raises `ValueError`.
- A NUL character (`\x00`) in a prompt or answer raises `ValueError`, on
  every store, because PostgreSQL cannot store it.
- One stored reply per message. Calling `record()` again for the same
  message returns the first reply; there are no regenerations or edits.

**Speed and scale**

- Every call reads and rebuilds the whole thread. p50 times, SQLite and
  PostgreSQL:

  | Turns in thread | `route()` | `record()` |
  |--:|--:|--:|
  | 1,000 | 85–92 ms | 33–53 ms |
  | 5,000 | 615–680 ms | 460–510 ms |

- Routing is CPU-bound: about 50–70 turns per second per process,
  whatever the number of threads. Scale with processes.
- 17–37% of messages are `TENTATIVE`. Each one costs an LLM call: about
  1 s typical, 2 s at p95, 10 s at most (the timeout).
- A failed LLM check keeps the rules' placement without raising. That
  covers a timeout, a rate limit or a content filter. At 16 checks at a
  time against one Azure deployment, 9% were rate-limited.
- `add_message()` has no fallback: if the provider refuses the reply, it
  raises and stores nothing.
- Writers on the same thread: after 5 version conflicts `record()` raises
  `StoreConflict`. Calling it again with the same `Turn` is safe.
- The viewer reloads every shown thread when anything changes. For 1,000
  threads of 10 turns that is 7 MB, taking 0.6 s on SQLite and 1.7 s on
  PostgreSQL.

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
