# branchy-chat

[![PyPI](https://img.shields.io/pypi/v/branchy-chat)](https://pypi.org/project/branchy-chat/)
[![Python](https://img.shields.io/pypi/pyversions/branchy-chat)](https://pypi.org/project/branchy-chat/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/saibhaskerraju/branchy/blob/master/LICENSE)

Conversation memory as a tree for LLM chat. Before each reply, branchy decides
where the new message belongs (the current branch, an earlier answer, or a new
topic) and sends the LLM only that branch's history.

- **Tree-shaped history.** A message can continue the current branch, return to
  another topic, branch off an earlier answer, or start a new topic.
- **Rules first, LLM only when unsure.** A rule-based router places every
  message without calling a model (10–25 ms per message in our tests, for
  conversations of up to 120 messages) and gives the same result on any
  machine. Only placements it marks uncertain are checked by your LLM.
- **Every placement explained.** The scores, the checks and the exact history
  sent to the LLM are stored with each message.
- **Any LLM supported by [LiteLLM](https://docs.litellm.ai/)** (OpenAI,
  Anthropic, Ollama, vLLM, a LiteLLM proxy, and more).
- **Works with any agent SDK.** `route()` gives you the routed history before
  your own model runs; `record()` stores the answer. branchy imports no SDK.
- **Async**, with a live HTML viewer of every conversation, and **SQLite
  storage** that is safe to share between processes.

## Installation

```bash
pip install branchy-chat
pip install "branchy-chat[postgres]"   # to store conversations in PostgreSQL
```

The package is installed as `branchy-chat` and imported as `branchy`. It needs
Python 3.12 or later. Dependencies: `pydantic`, `litellm`, `tokenizers`,
`aiosqlite`; the `postgres` extra adds `psycopg` and `psycopg-pool`. The
router's embedding model and data are bundled (about 9 MB), so routing needs
no downloads and no network access.

## Quick start

```python
import asyncio

from branchy import BranchingChat


async def main():
    async with BranchingChat(model="gpt-4o-mini", api_key="<your key>") as chat:
        turn = await chat.add_message("How do I build an index in Postgres?")
        print(turn.answer)                  # the LLM's answer
        print(await chat.describe(turn))    # ★ new topic

        turn = await chat.add_message("What if I need it to not lock the table?")
        print(await chat.describe(turn))    # ↳ continue under A1


asyncio.run(main())
```

Every method is a coroutine. `await chat.show_tree()` prints the whole tree as
text, and `await chat.explain(turn)` shows why a message was placed where it
was. To call your own model instead, see
[Using branchy with your own agent SDK](#using-branchy-with-your-own-agent-sdk).

`model` is required: it writes the replies and checks uncertain placements. Pass
any model string LiteLLM accepts, with a provider prefix where needed
(`model="anthropic/claude-haiku-5-5"`). For a LiteLLM proxy, Ollama or vLLM,
also set `api_base`.

## Example: five messages, one tree

One conversation that mixes two topics, in the order a person might really
write it. In each picture, **blue** is the history the LLM received for the new
message, **orange** is the new message and its reply, and **grey** is stored but
not sent. `U<n>` is the n-th user message and `A<n>` its reply.

![Turn 1, NEW: "How do I deploy my FastAPI app with Docker?" starts the Docker topic. No history is sent.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-1.svg)

![Turn 2, CONTINUE: "How do I add a healthcheck to the container?" continues under A1. The LLM receives U1 and A1.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-2.svg)

![Turn 3, NEW: "Unrelated: can you suggest a 3-day beginner workout plan?" starts a second topic. No history is sent, where a flat transcript would send the 4 Docker messages.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-3.svg)

![Turn 4, SWITCH: "What port should uvicorn listen on inside the container?" returns to the Docker branch under A2. The LLM receives U1, A1, U2 and A2; the workout plan is left out.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-4.svg)

![Turn 5, FORK: "Going back to the .dockerignore, should I also exclude tests and the .env file?" branches off A2, beside U4. The LLM receives U1, A1, U2 and A2; the port discussion and the workout plan are left out.](https://raw.githubusercontent.com/saibhaskerraju/branchy/master/docs/images/story-turn-5.svg)

| Turn | Message | Placement | History sent by branchy | A flat transcript sends |
|---|---|---|---|---|
| 1 | How do I deploy my FastAPI app with Docker? | new topic | none | none |
| 2 | How do I add a healthcheck to the container? | continue under A1 | 2 messages | 2 messages |
| 3 | Unrelated: can you suggest a 3-day beginner workout plan? | new topic | none | 4 messages |
| 4 | What port should uvicorn listen on inside the container? | switch to A2 | 4 messages | 6 messages |
| 5 | Going back to the .dockerignore, should I also exclude tests and the .env file? | fork under A2 | 4 messages (4,272 characters) | 8 messages (7,516 characters) |

What this shows:

- **Topics stay separate.** The workout question gets no Docker history, and
  the Docker questions never see the workout plan.
- **You can come back to a topic.** Turn 4 picks the Docker branch up where it
  left off, recognised by the words "uvicorn", "container" and "port".
- **Detours are dropped.** Turn 5 goes back to the setup and leaves out the port
  discussion, so the LLM receives 43% fewer characters than with a flat
  transcript.


## Concepts

| Term | Meaning |
|---|---|
| **Thread** | One whole conversation, named by `thread_id`. One `BranchingChat` serves many threads. |
| **Topic** | A first message and everything below it: one top-level entry in a thread's tree. Routing output names it `topic_id`, and lists scores in `topics`. |
| **Branch** | The path from a topic's first message down to one reply. A branch is exactly the history the LLM receives. |
| **Fork** | Two follow-ups under the same answer. Each follow-up starts its own branch. |
| **FIRM / TENTATIVE** | How sure the router is about a placement. TENTATIVE placements are checked by the LLM. |

## How routing works

Each user message gets exactly one reply, so the tree can only split at a reply.
For a new message the router chooses one parent: a reply, or none.

| Action | Parent | Effect |
|---|---|---|
| `CONTINUE` | the latest reply in the current branch | the branch grows |
| `SWITCH` | the latest reply of another topic or branch | that branch resumes |
| `FORK` | an earlier reply that already has a follow-up | a new branch beside that follow-up |
| `NEW` | none | a new topic |


### Accuracy

Measured with `eval/run.py` on labelled conversations. *Correct* means the
router chose the labelled parent; *history lost* means the parent the message
needed was not in the history sent to the LLM.

| Test set | Messages | Correct (rules) | History lost | TENTATIVE |
|---|---|---|---|---|
| Project set (written during development) | 67 | 94.0% (98.5% with the LLM check) | 2.9% | 31% |
| Short answers to an assistant question | 21 | 95.2% (100% with the LLM check) | 8.3% | 14% |
| [TopiOCQA](https://huggingface.co/datasets/McGill-NLP/TopiOCQA), one topic per conversation | 2,514 | 95.8% | 4.5% | 37% |
| TopiOCQA, two conversations interleaved | 2,165 | 80.8% | 20.0% | 35% |

The first two sets are small and written by the developers. TopiOCQA is
independent (crowd-written questions), but its topic returns are artificial:
two conversations spliced together. See [`eval/README.md`](eval/README.md).

### Placing a message yourself

```python
await chat.add_message("And which port?", reply_to=await chat.message_id("A1"))
await chat.add_message("A completely new question", new_topic=True)
```

`route()` takes the same two arguments.

Both skip routing and are recorded as `decided_by="explicit"`.

### Inspecting a placement

```python
turn = await chat.add_message("And which port?")
print(await chat.explain(turn))   # cues, every check, every score
turn.decision.action              # "NEW" | "CONTINUE" | "SWITCH" | "FORK"
turn.decision.confidence          # "FIRM" | "TENTATIVE"
turn.history                      # the branch the LLM received, oldest first
```

The full algorithm and its thresholds are specified in
[ADR 0002](decisions/0002-routing-algorithm.md).

## Using branchy with your own agent SDK

`add_message()` routes, asks branchy's model for the reply, and saves both.
When your own agent writes the answer (LangGraph, the OpenAI Agents SDK, plain
HTTP calls), split it in two:

```python
turn = await chat.route(prompt, thread_id=conversation_id, message_id=request_id)
answer = await my_agent(turn.messages)   # any model, any SDK
turn = await chat.record(turn, answer)
```

- `route()` places the message and returns a `Turn`. It writes nothing.
- `record()` saves the turn with its full routing record, and returns the
  `Turn` as stored.

| `Turn` field | Meaning |
|---|---|
| `thread_id` | the conversation |
| `message_id` | the user message id: yours, or a generated uuid4 |
| `prompt` | the user message |
| `decision` | the placement (`RoutingDecision`), after the LLM check if it ran |
| `history` | the routed branch as `[{"role", "content"}]`, oldest first, without the prompt |
| `messages` | `history` plus the prompt: pass this to your model |
| `base_version` | the thread's version when it was routed |
| `replayed` | `True` when `route()` found the turn already stored |
| `answer` | `None` until recorded |

`history` and `messages` hold no system message and no tool calls: add your
own system prompt, and keep tool traffic inside your agent. A `Turn` can be
serialised (`turn.model_dump()`), and recorded by another process. It is
trusted server-side state: do not send it through clients.

**Rules for an application:**

- **One `BranchingChat` per application,** created inside the event loop that
  uses it (one `asyncio.run(main())`, or your server's lifespan). A call from
  another event loop raises `RuntimeError`. Pass `thread_id` per call.
- **Ids** (`thread_id`, `message_id`) must match `^[A-Za-z0-9._:-]{1,128}$`.
  SDK ids such as uuids or `run-123:step-4` fit. A message id is unique within
  its thread.
- **Retries are safe with a `message_id`.** Once a turn is recorded, `route()`
  and `record()` with the same id (and the same prompt) return the stored turn
  and write nothing. The first recorded answer wins.
- **Turns that overlap are recorded, not ordered.** If another turn was saved
  on the same thread between your `route()` and `record()`, branchy keeps the
  placement your model's history came from, recomputes only the action (for
  example `CONTINUE` becomes `FORK`), and marks the decision `stale`. It never
  routes again.

### LangGraph

Route once per user message, around the whole agent run, so tool calls inside
the run do not trigger routing:

```python
turn = await chat.route(user_text, thread_id=thread_id, message_id=run_id)
result = await agent.ainvoke({"messages": turn.messages})
await chat.record(turn, result["messages"][-1].content)
```

### OpenAI SDK

[`examples/openai_sdk.py`](https://github.com/saibhaskerraju/branchy/blob/master/examples/openai_sdk.py)
is a 30-line chat loop: `route()`, a call through `AsyncOpenAI`, then
`record()`.

### FastAPI

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI
from branchy import BranchingChat

chat: BranchingChat


@asynccontextmanager
async def lifespan(app: FastAPI):
    global chat
    async with BranchingChat(model="gpt-4o-mini", api_key="<your key>") as chat:
        app.mount("/branchy", chat.viewer_app())   # optional viewer
        yield


app = FastAPI(lifespan=lifespan)


@app.post("/chat/{thread_id}")
async def post_message(thread_id: str, text: str, request_id: str):
    turn = await chat.route(text, thread_id=thread_id, message_id=request_id)
    answer = await my_agent(turn.messages)
    return (await chat.record(turn, answer)).answer
```

**Accuracy limit.** Routing is the same as with `add_message()`, including its
weak spot: on TopiOCQA's interleaved conversations, 48% of returns to an
earlier topic were placed correctly (see [Limitations](#limitations)). When
your app knows better, pass `reply_to=` or `new_topic=` to `route()`.

## Tree viewer

An HTML view of every conversation, with no extra dependencies. Each message is
a box in a collapsible tree, with badges for the routing action, `tentative`,
`active` (the latest reply) and fork points. Selecting a message shows its prompt
and reply, the routing decision with all scores, the path to the top, and the
exact history the LLM received. The page refreshes automatically when the tree
changes.

The viewer is a development and debugging tool. **It has no authentication.**

### Inside a web app (recommended)

`chat.viewer_app()` is an ASGI app; mount it as in the
[FastAPI example](#fastapi), then open `http://<your app>/branchy/`. The viewer
then shares your app's port, middleware and authentication; mount it behind
whatever protects the rest of your app. `chat.viewer_app(threads=["t1", "t2"])`
shows only those threads.

### Standalone (scripts, notebooks, console apps)

```python
async with BranchingChat(model="gpt-4o-mini", api_key="<your key>", viewer=True) as chat:
    await chat.add_message("hello")   # the viewer starts at the first call
    print(chat.viewer_url)            # http://127.0.0.1:8787
# leaving the block stops the viewer and closes the store
```

The viewer runs as a task on your event loop, so it serves pages while your
program awaits, and stops when the loop ends. `await chat.start_viewer()`
starts it directly.

| Option | Default | Notes |
|---|---|---|
| `viewer_port` | `8787` | `0` lets the OS choose. A busy port falls back to a free one, with a warning. |
| `viewer_host` | `127.0.0.1` | Inside a container, use `0.0.0.0` and publish the port, or mount the viewer in your app. |
| `viewer_refresh_seconds` | `2` | How often the page checks for changes. |
| `viewer_policy` | `"auto"` | `"auto"` does not start the standalone viewer when a web server module (uvicorn, hypercorn, gunicorn, daphne, granian) is loaded; `"allow"` always starts it; `"deny"` never does. A direct `await chat.start_viewer()` always starts it. |
| `viewer_threads` | `None` | Show only these thread ids. |

Setting the environment variable `BRANCHY_VIEWER_DISABLE=1` turns the viewer
off everywhere. The page escapes every id and text it shows.

### Static export and external viewing

```python
await chat.export_viewer_html("tree.html")   # one thread, as one self-contained HTML file
```

To view a store from outside the app (for example, a SQLite file on a Docker
volume, or the app's Postgres database), run the viewer on its own. It only
reads conversations:

```bash
python -m branchy.viewer --store /path/to/branchy.sqlite3 --port 8787
python -m branchy.viewer --store postgresql://user:pass@host/app --thread support-42
```

- `--store` takes a SQLite path, `sqlite:///path` or a `postgresql://` URL.
  Without it the viewer uses `--db` (the 0.5.0 name, still accepted), then the
  environment variable `BRANCHY_STORE`.
- `--thread ID` (repeatable) shows only those threads. It is required for
  Postgres, so the viewer never loads every conversation in a shared database.
- `--host`, `--port` and `--refresh` work as in the table above.
- The start-up line prints the store with its password hidden.

## Storage

By default every message is saved to `.branchy/branchy.sqlite3` (SQLite in WAL
mode, through `aiosqlite`).

```python
BranchingChat(model="...", store="path/to/chat.sqlite3", thread_id="support")
BranchingChat(model="...", store="postgresql://user:pass@host/app")  # needs [postgres]
BranchingChat(model="...", store=None)            # in memory only (MemoryStore)
BranchingChat(model="...", store=SQLiteStore(p))  # a store you open and close yourself
```

`thread_id=` in the constructor is only the default for calls that pass none.
A `store=` string with `://` goes through `open_store(url)`: `sqlite:///path`
or a plain path opens `SQLiteStore`, `postgresql://` (or `postgres://`) opens
`PostgresStore`.

branchy keeps no conversation in memory: every call loads the thread from the
store, so several processes can share one database.

- Each turn is saved in one transaction that checks the thread's version.
- If another turn was saved first, `record()` reloads and re-applies the same
  placement (see above), up to 5 attempts, then raises `StoreConflict`.
  Calling `record()` again with the same `Turn` is safe.
- The router's only memory is a bounded cache of per-message data
  (`memo_size=10_000` messages). Losing it never changes a result.

Database files from 0.4.0 open unchanged.

### SQLite or Postgres

| | SQLite (default) | Postgres |
|---|---|---|
| Install | included | `branchy-chat[postgres]` |
| Processes | several on one machine, sharing one file | any number, on any machines |
| Writers | one at a time for the whole file | one at a time per thread; different threads never wait |
| Viewer | can show every thread | needs a thread filter (`viewer_threads=`, `viewer_app(threads=)`, `--thread`) |
| Use it for | scripts, notebooks, one server | several app instances behind a load balancer |

### Postgres setup

```python
from branchy import BranchingChat
from branchy.stores import PostgresStore

# a connection string: branchy opens a pool and closes it in aclose()
chat = BranchingChat(model="...", store="postgresql://user:pass@host/app")

# or your own store: another schema, pool sizes, or a pool you already have
store = PostgresStore("postgresql://user:pass@host/app", schema="branchy",
                      min_size=1, max_size=10)
store = PostgresStore(pool=my_async_connection_pool)  # branchy never closes your pool
chat = BranchingChat(model="...", store=store)
```

- **Tables.** By default branchy creates its tables in the schema `branchy` on
  first use. Instances starting together are safe: the creation runs under an
  advisory lock. The schema version is stored in a `meta` table, and a
  database written by a newer branchy is refused.
- **An app role that may not create tables.** Create them once with an admin
  role, then pass `create_schema=False`. branchy then checks that the tables
  exist and raises an error naming `--create-schema` if they do not.

  ```bash
  python -m branchy.stores.postgres --create-schema postgresql://admin@host/app [--schema branchy]
  ```

- **Isolation.** Each load is one `REPEATABLE READ READ ONLY` transaction; a
  save locks the thread's row, so `record()` on one thread waits for the save
  before it and then re-applies its placement.
- **The viewer command** reads `BRANCHY_STORE` when `--store` is not given, so
  a container can set it once (see
  [Static export and external viewing](#static-export-and-external-viewing)).

## Limitations

- **English only.** Cue phrases ("going back to", "unrelated", …) are English.
- **Limited world knowledge in the rules.** The built-in embedding model knows
  word similarity, not facts: it cannot tell that "a soft one" after a joke
  means a boiled egg. Such cases are usually TENTATIVE and go to the LLM.
- **Returning to an earlier topic after a detour is unreliable.** On TopiOCQA's
  interleaved conversations, 48% of returns were placed correctly. A return that
  names the topic ("What port should uvicorn use?") works; one that only points
  ("what about the latter?") stays in the current topic.
- **Short follow-ups with no pointer can start a new topic.** "who was the
  director?" or "how much?" share no words with the conversation and contain no
  "it" or "that", so the router may start a new topic, often as FIRM (no LLM
  check). This was 70 of 2,514 TopiOCQA messages.
- **One common shared word can pull a short message to another topic.** "where
  was she born?" can move to another topic whose answers mention "born".
- **Automatic forks are often wrong.** On TopiOCQA, 36–41% of forks were
  acceptable: phrases like "mentioned previously" trigger a fork to the wrong
  earlier answer. Use `reply_to=` to fork explicitly.
- **Extra latency on uncertain messages.** Each TENTATIVE placement adds one
  short model call before the reply (about 1 s in our tests).
- **Data sent to your model provider.** The routing check sends short excerpts
  of the conversation (up to 300 characters per reply) to the same provider as
  the replies.
- **One reply per message.** Regenerating a reply as a second version is not
  supported.

## API reference

- `BranchingChat(*, model, api_key=None, api_base=None, router_config=None, system_prompt=None, store="default", thread_id="default", memo_size=10_000, viewer=False, viewer_policy="auto", viewer_threads=None, viewer_host="127.0.0.1", viewer_port=8787, viewer_refresh_seconds=2)`: use it as `async with`, or call `await chat.aclose()`.
  - `model` is required: any [litellm](https://docs.litellm.ai/docs/providers) model string. It writes the replies in `add_message()` and checks TENTATIVE placements.
  - `store`: `"default"` (`.branchy/branchy.sqlite3`), a file path, a URL (`sqlite:///path`, `postgresql://...`), any async `TreeStore`, or `None` (memory only). `aclose()` closes only a store that branchy opened.
  - `viewer=True` on a `PostgresStore` needs `viewer_threads=`; without it the constructor raises `ValueError`.
  - `await route(prompt, *, thread_id=None, message_id=None, reply_to=None, new_topic=False) -> Turn`: places the message; writes nothing.
  - `await record(turn, final_answer) -> Turn`: saves the turn; returns it as stored.
  - `await add_message(prompt, assistant_message=None, *, thread_id=None, message_id=None, reply_to=None, new_topic=False) -> Turn`: `route()`, the reply (yours, or the model's), then `record()`. The reply is `turn.answer`.
  - `await show_tree(thread_id=None)`, `await show_subtree(message_id, thread_id=None)`: the thread as text, with `U<n>`/`A<n>` labels.
  - `await describe(turn)`: one line, such as `⑂ fork under A1 (sister of U2)`. `await explain(turn)`: the full decision.
  - `await message_id("A3", thread_id=None)`: the id behind a label.
  - `viewer_app(threads=None)` (ASGI), `await start_viewer()`, `await stop_viewer()`, `viewer_url`, `await export_viewer_html(path, thread_id=None)`.
- `Turn`: see [the table above](#using-branchy-with-your-own-agent-sdk).
- `RoutingDecision`: `action`, `target_message_id`, `confidence`, `decided_by` (`"rules"`, `"explicit"` or `"llm"`), `uncertainty` (`"band"`, `"reference"` or `"margin"` when TENTATIVE), `llm`, `reason`, `cues`, `gates`, `topic_id`, `topics`, `candidates`, and, once recorded, `base_version`, `saved_version`, `stale` and `reclassified_from`. Records stored by 0.4.0 (`thread_id`, `threads`) still load.
- `ConversationTree`: `messages` (a dict of id → `MessageNode`), `get_path_to_root(message_id)` (root first), `get_root_messages()`, `to_dict()`, `from_dict(data)`. Build one from a stored thread with `ConversationTree.from_dict(await store.load(thread_id))`.
- `MessageNode` (`from branchy.models import MessageNode`): `message_id`, `content`, `node_type` (`"user"` or `"assistant"`), `parent_message_id`, `child_message_ids`, `created_seq`, `created_at`, `tentative`, `routing` (the placement, as a dict, on user messages).
- `ThreadRouter(config=RouterConfig(), memo_size=10_000)`: `.route(tree, message, *, reply_to=None, new_topic=False) -> RoutingDecision`. Rules only; synchronous; never calls an LLM.
- `RouterConfig`: every routing threshold (see [ADR 0002](decisions/0002-routing-algorithm.md)).
- Stores (`branchy.stores`, also exported from `branchy`): the async `TreeStore` protocol (`load`, `version`, `save_turn`, `list_threads`, `snapshot_all`, `global_version`, `aclose`), `SQLiteStore(path=".branchy/branchy.sqlite3")`, `MemoryStore()`, `StoreConflict`, and `open_store(url)` (a path or URL to an unopened store).
  - `branchy.stores.PostgresStore(conninfo=None, *, pool=None, schema="branchy", min_size=1, max_size=10, create_schema=True)` (needs `branchy-chat[postgres]`): pass exactly one of `conninfo` and `pool`. `await create_schema()` creates the tables now. `python -m branchy.stores.postgres --create-schema URL [--schema S]` does the same from a shell.
- Viewer command: `python -m branchy.viewer [--store PATH_OR_URL | --db PATH] [--thread ID ...] [--host H] [--port P] [--refresh S]`; the store defaults to `$BRANCHY_STORE`.
- Viewer, over async providers:
  - `asgi_app(snapshot_provider, refresh_seconds=2, version_provider=None, thread_provider=None)`.
  - `TreeViewer(snapshot_provider, host="127.0.0.1", port=8787, refresh_seconds=2, version_provider=None, thread_provider=None)`: `await start()`, `await serve_forever()`, `await stop()`, `url`.
  - `render_static_html(snapshot)`: one self-contained HTML file.
  - `version_provider` returns the summed thread versions, so a poll of unchanged threads returns early; `thread_provider(thread_id)` loads one thread for the node detail route.
- `branchy.router` also exports `RoutingJudge` (the LLM check of TENTATIVE placements, [ADR 0004](decisions/0004-llm-review-of-tentative-decisions.md): `prepare()`, then your model call, then `conclude()`) and `LLMReview` (its result, stored in `RoutingDecision.llm`).

## Design decisions

The reasoning behind the design is recorded as architecture decision records
(ADRs):

| ADR | Topic |
|---|---|
| [0001](decisions/0001-message-tree-and-placement.md) | The message tree, and what the router decides |
| [0002](decisions/0002-routing-algorithm.md) | The routing algorithm, its thresholds and the evidence for them |
| [0003](decisions/0003-static-embeddings-and-background-corpus.md) | The built-in embedding model and its background data |
| [0004](decisions/0004-llm-review-of-tentative-decisions.md) | LLM review of TENTATIVE placements |
| [0005](decisions/0005-async-route-record-postgres.md) | The async `route()`/`record()` API and stores ([full design](docs/designs/0005-async-route-record-postgres.md)) |

## Development

```bash
git clone https://github.com/saibhaskerraju/branchy.git
cd branchy
uv sync                              # installs the package and pytest
uv run pytest                        # tests (offline: the LLM is replaced by a fake)
BRANCHY_TEST_POSTGRES_DSN=postgresql://user:pass@localhost/test uv run pytest   # also on Postgres (CI runs this)
python eval/summary.py --check-baseline eval/baseline.json   # routing must match the recorded counts (CI runs this)
python eval/run.py --verbose         # routing accuracy on labelled conversations
python eval/run.py --llm             # the same, with the LLM check (needs LLM_MODEL, LLM_API_KEY)
python tools/build_topiocqa_eval.py  # download and convert the TopiOCQA test sets (not run by default)
python eval/run.py eval/scenarios-topiocqa/chains.json
python tools/build_router_data.py    # rebuild the bundled router data (downloads sources)
```

TopiOCQA is licensed CC BY-NC-SA 4.0, so the converted files are git-ignored and
never shipped. Ideas that are recorded but not scheduled (a trained cue
classifier, typo tolerance, untested scenarios) are in [`docs/ideas/`](docs/ideas/).

[`examples/terminal.py`](https://github.com/saibhaskerraju/branchy/blob/master/examples/terminal.py)
is an interactive chat for trying branchy. It reads `LLM_MODEL`, `LLM_API_KEY`
and `LLM_API_BASE` from the environment, prints each answer and its history as
JSON, and starts the viewer. Commands: `/tree`, `/why`, `/quit`.
[`examples/openai_sdk.py`](https://github.com/saibhaskerraju/branchy/blob/master/examples/openai_sdk.py)
does the same with your own model call.

The repository includes a dev container. If you use Claude Code, it also
installs `arxiv-mcp-server`, which `.mcp.json` registers as an MCP server.

`compose.yml` starts a `postgres` service (Postgres 16, a throwaway test
database) next to the dev container and sets `BRANCHY_TEST_POSTGRES_DSN` to
it, so the tests run on every store, Postgres included:

```bash
make test               # every test, Postgres included
make test-postgres      # only the PostgresStore tests
make test-no-postgres   # skip the Postgres tests
make check              # make test, then the routing accuracy table
```

When the variable is set but Postgres is not reachable, the tests stop at once
and say so (start it with `docker compose up -d postgres`).

See [`eval/README.md`](https://github.com/saibhaskerraju/branchy/blob/master/eval/README.md)
for the evaluation method and metrics, and
[`CHANGELOG.md`](https://github.com/saibhaskerraju/branchy/blob/master/CHANGELOG.md)
for changes between versions.

## License

Licensed under the [Apache License 2.0](https://github.com/saibhaskerraju/branchy/blob/master/LICENSE).
Copyright 2026 Bhasker Raju.

If you redistribute branchy-chat or a work based on it, the license requires you
to keep the copyright notice and to include the attribution notices from the
[`NOTICE`](https://github.com/saibhaskerraju/branchy/blob/master/NOTICE) file.

### Credits

- Embeddings: [potion-base-8M](https://huggingface.co/minishlab/potion-base-8M)
  by MinishLab (MIT License), quantised to int8.
- Background statistics derived from
  [WildChat-1M](https://huggingface.co/datasets/allenai/WildChat-1M) (Allen
  Institute for AI, ODC-BY) and
  [OpenAssistant oasst2](https://huggingface.co/datasets/OpenAssistant/oasst2)
  (Apache License 2.0). No prompt text is included.
