from __future__ import annotations

import asyncio
import json
import sys

import pytest

from branchy import BranchingChat, ConversationTree
from branchy.stores import SQLiteStore
from branchy.viewer.core import ViewerCore

CANNED = {
    "How do I deploy a Flask app with Docker?":
        "Write a Dockerfile using the python:3.12-slim base image, then docker build and run.",
    "How do I add a healthcheck to the container?":
        "Add a HEALTHCHECK line to the Dockerfile that curls /health.",
    "Give me a vegan pasta sauce recipe":
        "Creamy tomato-basil: onion, garlic, tomatoes, cashews, basil.",
}

MODEL = "openai/fake-model"  # litellm.acompletion is replaced by the fake_llm fixture

anyio = pytest.mark.anyio


async def asgi_get(app, path, query="", headers=()):
    """(status, headers, body) of one GET through an ASGI app."""
    scope = {"type": "http", "method": "GET", "path": path, "root_path": "",
             "query_string": query.encode(),
             "headers": [(k.encode(), v.encode()) for k, v in headers]}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = sent[0]
    return (start["status"],
            {k.decode(): v.decode() for k, v in start["headers"]},
            b"".join(m.get("body", b"") for m in sent[1:]))


# ------------------------------------------------------------ chat

@anyio
async def test_history_is_the_path_to_root(tmp_path, fake_llm):
    fake_llm.replies = CANNED
    async with BranchingChat(model=MODEL) as chat:
        for m in CANNED:
            await chat.add_message(m)
    h = fake_llm.histories()
    assert h[0] == []
    assert [m["role"] for m in h[1]] == ["user", "assistant"]
    assert h[2] == []  # new topic: no history
    assert fake_llm.judge_calls == []  # all FIRM: routing never called the model


def test_model_is_required():
    with pytest.raises(ValueError):
        BranchingChat(model="")


def test_sqlite_by_default_in_the_working_directory(tmp_path, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="branchy"):
        chat = BranchingChat(model=MODEL)
    assert isinstance(chat.store, SQLiteStore)
    path = tmp_path / ".branchy" / "branchy.sqlite3"
    assert chat.store.path == str(path)
    assert [r.path for r in caplog.records if r.getMessage() == "store.sqlite"] == [str(path)]


def test_postgres_url_selects_postgres():
    from branchy.stores import PostgresStore

    chat = BranchingChat(model=MODEL, postgres_url="postgresql://u:p@localhost/db")
    assert isinstance(chat.store, PostgresStore)  # no I/O until the first call
    assert isinstance(BranchingChat(model=MODEL, postgres_url="postgres://h/db").store,
                      PostgresStore)
    for bad in ("sqlite:///x.db", "x.db", "redis://localhost"):
        with pytest.raises(ValueError, match="postgres_url must be"):
            BranchingChat(model=MODEL, postgres_url=bad)


def test_there_is_no_store_option():
    with pytest.raises(TypeError):
        BranchingChat(model=MODEL, store=None)


def test_postgres_viewer_needs_a_thread_filter():
    with pytest.raises(ValueError, match="thread filter"):
        BranchingChat(model=MODEL, postgres_url="postgres://u:p@localhost/db",
                      viewer=True)
    chat = BranchingChat(model=MODEL, postgres_url="postgres://u:p@localhost/db")
    with pytest.raises(ValueError, match="thread filter"):
        chat.viewer_app()
    chat.viewer_app(threads=["t1"])  # fine with a filter


@anyio
async def test_reload_from_store_routes_identically(fake_llm):
    fake_llm.replies = CANNED
    prompt = "Should the healthcheck use curl or wget?"
    async with BranchingChat(model=MODEL, thread_id="t") as chat:
        for m in CANNED:
            await chat.add_message(m)
        live = (await chat.route(prompt, message_id="q")).decision
        tree = ConversationTree.from_dict(await chat.store.load("t"))
        assert len(tree.messages) == 6
        direct = chat.router.route(tree, prompt)
    async with BranchingChat(model=MODEL, thread_id="t") as chat:
        again = (await chat.route(prompt, message_id="q")).decision
    assert again.model_dump() == live.model_dump()
    assert (direct.action, direct.target_message_id) == (live.action, live.target_message_id)


@anyio
async def test_reply_to_and_new_topic_through_chat(fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?")
        a1 = await chat.message_id("A1")
        await chat.add_message("How do I add a healthcheck to the container?")
        t3 = await chat.add_message("and the port?", reply_to=a1)
        assert t3.decision.action == "FORK" and t3.decision.target_message_id == a1
        t4 = await chat.add_message("How do I add a healthcheck to the container?",
                                    new_topic=True)
        assert t4.decision.target_message_id is None
        snap = await chat.store.load("default")
    parents = {n["message_id"]: n["parent_message_id"] for n in snap["nodes"]}
    assert parents[t3.message_id] == a1 and parents[t4.message_id] is None


@anyio
async def test_readable_views(fake_llm):
    fake_llm.replies = CANNED
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?")
        t2 = await chat.add_message("How do I add a healthcheck to the container?")
        assert t2.answer == CANNED["How do I add a healthcheck to the container?"]
        assert await chat.describe(t2) == "↳ continue under A1"
        a1 = await chat.message_id("a1")
        t3 = await chat.add_message("and the port?", reply_to=a1)
        assert await chat.describe(t3) == "⑂ fork under A1 (sister of U2) [explicit]"
        tree = await chat.show_tree()
        assert tree.splitlines()[0] == "(conversation)"
        assert "U3 and the port? ⑂" in tree and "← active" in tree
        assert (await chat.show_subtree(await chat.message_id("U2"))).startswith("U2 ")
        assert "decided_by=explicit" in await chat.explain(t3)
        assert await chat.message_id("A9") is None
        assert await chat.show_tree("empty") == "(empty)"


@anyio
async def test_script_tag_id_is_rejected(fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        with pytest.raises(ValueError):
            await chat.route("hi", message_id="<script>alert(1)</script>")
        with pytest.raises(ValueError):
            await chat.route("hi", thread_id="a b")


@anyio
async def test_export_viewer_html(tmp_path, fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?",
                               "Use </script> carefully.")
        out = tmp_path / "v" / "page.html"
        await chat.export_viewer_html(out)
    html = out.read_text("utf-8")
    assert "\\u003c/script\\u003e carefully" in html and "Use </script>" not in html
    # the data block comes before the page script that reads it
    assert html.index('id="snapshot"') < html.index("(function ()")


def test_refresh_stickers_matches_build_sticker():
    """The one-pass refresh gives exactly the per-topic reference result."""
    from pathlib import Path

    from branchy import ThreadRouter
    from branchy.router.sticker import build_sticker

    router = ThreadRouter()
    tree = ConversationTree()
    scen = Path(__file__).resolve().parents[1] / "eval" / "scenarios" / "handwritten.json"
    for conv in json.loads(scen.read_text("utf-8"))[:5]:
        for turn in conv["turns"]:
            d = router.route(tree, turn["user"])
            tree.add_message(turn["user"], turn["assistant"],
                             parent_message_id=d.target_message_id)
            tree.refresh_stickers()
    roots = tree.get_root_messages()
    assert len(roots) >= 5
    for r in roots:
        assert tree.stickers[r.message_id].text == build_sticker(tree, r.message_id)


# ------------------------------------------------------------ viewer

@anyio
async def test_viewer_app_serves_the_conversation(tmp_path, fake_llm):
    fake_llm.replies = CANNED
    async with BranchingChat(model=MODEL) as chat:
        for m in CANNED:
            await chat.add_message(m)
        app = chat.viewer_app()
        status, _, page = await asgi_get(app, "/")
        assert status == 200 and b"branchy tree" in page
        status, _, body = await asgi_get(app, "/api/tree")
        tree = json.loads(body)["trees"][0]
        assert tree["thread_id"] == tree["tree_id"] == "default"
        nodes = tree["nodes"]
        assert len(nodes) == 6
        routed = [n["routing"] for n in nodes if n["node_type"] == "user"]
        assert [r["action"] for r in routed] == ["NEW", "CONTINUE", "NEW"]
        status, _, detail = await asgi_get(
            app, "/api/node", f"thread=default&id={nodes[2]['message_id']}")
        assert status == 200
        detail = json.loads(detail)
        assert "How do I deploy" in detail["history"] and detail["thread_id"] == "default"
        status, _, _ = await asgi_get(app, "/api/node", "thread=other&id=x")
        assert status == 404


@anyio
async def test_viewer_skips_snapshot_when_version_unchanged(tmp_path, fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?")
        loads = []

        async def counting():
            loads.append(1)
            return await chat.store.snapshot_all()

        core = ViewerCore(counting, version_provider=chat.store.fingerprint)
        status, headers, _ = await core.handle("GET", "/api/tree")
        assert status == 200 and len(loads) == 1
        etag = headers["etag"]
        status, headers2, body = await core.handle("GET", "/api/tree", etag)
        assert status == 304 and body == b"" and len(loads) == 1  # nothing loaded
        assert headers2["etag"] == etag
        await chat.add_message("Give me a vegan pasta sauce recipe")
        status, headers3, _ = await core.handle("GET", "/api/tree", etag)
        assert status == 200 and len(loads) == 2 and headers3["etag"] != etag


@anyio
async def test_etag_is_the_same_on_every_app_instance(fake_llm):
    """Two viewers over one database (two app instances behind a load
    balancer) give the same ETag, so a poll that lands on the other instance
    still gets 304 instead of the whole tree."""
    async with BranchingChat(model=MODEL) as a, BranchingChat(model=MODEL) as b:
        await a.add_message("How do I deploy a Flask app with Docker?", "docker")
        _, headers_a, _ = await asgi_get(a.viewer_app(), "/api/tree")
        status, headers_b, body = await asgi_get(
            b.viewer_app(), "/api/tree", headers=[("if-none-match", headers_a["etag"])])
        assert status == 304 and body == b"" and headers_b["etag"] == headers_a["etag"]
        # without a version source the ETag hashes the body: also the same
        one = ViewerCore(a.store.snapshot_all)
        two = ViewerCore(b.store.snapshot_all)
        assert (await one.handle("GET", "/api/tree"))[1]["etag"] == \
            (await two.handle("GET", "/api/tree"))[1]["etag"]


@anyio
async def test_same_message_id_in_two_threads_has_its_own_detail(fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?", "docker",
                               thread_id="a", message_id="m1")
        await chat.add_message("Give me a vegan pasta sauce recipe", "pasta",
                               thread_id="b", message_id="m1")
        app = chat.viewer_app()
        details = {}
        for t in ("a", "b"):
            status, _, body = await asgi_get(app, "/api/node", f"thread={t}&id=m1")
            assert status == 200
            details[t] = json.loads(body)["node"]["content"]
    assert details == {"a": "How do I deploy a Flask app with Docker?",
                       "b": "Give me a vegan pasta sauce recipe"}


@anyio
async def test_viewer_thread_filter(fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("first", "one", thread_id="a")
        await chat.add_message("second", "two", thread_id="b")
        app = chat.viewer_app(threads=["b"])
        _, _, body = await asgi_get(app, "/api/tree")
        assert [t["thread_id"] for t in json.loads(body)["trees"]] == ["b"]
        a_node = (await chat.store.load("a"))["nodes"][0]["message_id"]
        status, _, _ = await asgi_get(app, "/api/node", f"thread=a&id={a_node}")
        assert status == 404  # outside the filter


@anyio
async def test_old_snapshot_renders():
    """A 0.4.0 snapshot: only tree_id, routing with thread_id/threads."""
    old = {"schema": 1, "tree_id": "legacy", "version": 1, "seq": 2,
           "active_root_id": "u1", "stickers": [],
           "nodes": [
               {"message_id": "u1", "parent_message_id": None, "node_type": "user",
                "content": "hi", "child_message_ids": ["a1"], "created_seq": 1,
                "created_at": "", "tentative": False,
                "routing": {"action": "NEW", "target_message_id": None,
                            "confidence": "FIRM", "decided_by": "rules",
                            "reason": "empty", "thread_id": None, "threads": []}},
               {"message_id": "a1", "parent_message_id": "u1",
                "node_type": "assistant", "content": "hello",
                "child_message_ids": [], "created_seq": 2, "created_at": "",
                "tentative": False, "routing": None}]}

    async def provider():
        return old

    core = ViewerCore(provider)
    status, _, body = await core.handle("GET", "/api/tree")
    assert status == 200 and json.loads(body)["trees"][0]["thread_id"] == "legacy"
    status, _, body = await core.handle("GET", "/api/node", query="thread=legacy&id=u1")
    assert status == 200 and json.loads(body)["node"]["content"] == "hi"


async def http_get(url: str, path: str) -> tuple[int, bytes]:
    host, port = url.removeprefix("http://").split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


@anyio
async def test_asyncio_server(fake_llm):
    async with BranchingChat(model=MODEL, viewer_port=0) as chat:
        await chat.add_message("How do I deploy a Flask app with Docker?", "docker")
        await chat.start_viewer()
        url = chat.viewer_url
        assert url is not None
        status, page = await http_get(url, "/")
        assert status == 200 and b"branchy tree" in page
        status, body = await http_get(url, "/api/tree")
        assert status == 200 and len(json.loads(body)["trees"][0]["nodes"]) == 2
        status, _ = await http_get(url, "/nope")
        assert status == 404
    assert chat.viewer_url is None  # stopped by aclose()


def test_viewer_true_starts_under_asyncio_run(fake_llm, monkeypatch):
    from branchy.viewer import server

    for name in server._WEB_SERVERS:
        monkeypatch.delitem(sys.modules, name, raising=False)

    async def main():
        chat = BranchingChat(model=MODEL, viewer=True, viewer_port=0)
        await chat.add_message("hi", "hello")
        url = chat.viewer_url
        status, _ = await http_get(url, "/api/tree")
        await chat.aclose()
        return url, status

    url, status = asyncio.run(main())
    assert url and status == 200


def test_viewer_auto_is_suppressed_under_a_web_server(fake_llm, monkeypatch):
    import types

    monkeypatch.setitem(sys.modules, "uvicorn", types.ModuleType("uvicorn"))

    async def main():
        chat = BranchingChat(model=MODEL, viewer=True, viewer_port=0)
        await chat.add_message("hi", "hello")
        url = chat.viewer_url
        await chat.start_viewer()  # a direct call counts as "allow"
        direct = chat.viewer_url
        await chat.aclose()
        return url, direct

    url, direct = asyncio.run(main())
    assert url is None and direct is not None


def test_one_event_loop_only(fake_llm):
    chat = BranchingChat(model=MODEL)
    asyncio.run(chat.add_message("hi", "hello"))
    with pytest.raises(RuntimeError, match="another event loop"):
        asyncio.run(chat.add_message("again", "hello"))


@anyio
async def test_aclose_closes_the_store_and_data_survives(fake_llm):
    async with BranchingChat(model=MODEL) as chat:
        await chat.add_message("hi", "hello")
    async with BranchingChat(model=MODEL) as again:  # an app restart
        assert await again.store.version("default") == 1
