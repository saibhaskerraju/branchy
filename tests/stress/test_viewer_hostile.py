"""The viewer under hostile data (docs/test-plan.md, section 5).

- Message text full of HTML and script (as IRC logs and WildChat prompts
  have) must stay text: rendered in a real browser (headless Chromium via
  Playwright), every node clicked, the live page and the static export.
  Payloads set window.__xss or open a dialog if they ever run.
- The static export's inlined JSON must survive an HTML5 parser intact.
- ETag: unchanged with no writes, new after every write, equal across two
  app instances, consistent under concurrent polling and writing.
- Thread filter on Postgres: a thread not listed is never served, whatever
  the request.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from stress_helpers import PG_DSN, make_chat

pytestmark = pytest.mark.anyio

PAYLOADS = [
    "<script>window.__xss=1</script>",
    "<img src=x onerror=\"window.__xss=2\">",
    "\"><svg onload=\"window.__xss=3\">",
    "'><img src=x onerror='window.__xss=4'>",
    "</script><script>window.__xss=5</script>",
    "<!--<script>",                                   # HTML double-escape state
    "</pre><img src=x onerror=window.__xss=6>",
    "<iframe srcdoc=\"<script>parent.__xss=7</script>\"></iframe>",
    "javascript:window.__xss=8",
    "<a href=\"javascript:window.__xss=9\">click</a>",
    "{{constructor.constructor('window.__xss=10')()}}",
    "   line separators </SCRIPT ><script>window.__xss=11</script>",
    "<style>*{display:none!important}</style>",
    "<textarea><img src=x onerror=window.__xss=12></textarea>",
    "&lt;script&gt;already escaped&lt;/script&gt;",
    "<details open ontoggle=\"window.__xss=13\">",
    "<body onload=window.__xss=14>",
]


COMMENT_SCRIPT = "<!--<script>"  # broke the static export before BUG-7 was fixed


async def seed(chat, thread="t", payloads=PAYLOADS):
    for i, p in enumerate(payloads):
        kw = {"new_topic": True} if i % 5 == 0 else {}
        await chat.add_message(f"Q{i} {p}", f"A{i} {p}", thread_id=thread, **kw)


def playwright_or_skip():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed (uv sync --group dev; playwright install chromium)")
    return async_playwright


async def exercise_page(url: str, expect_boxes: int) -> dict:
    """Open url, click every node, read the detail pane; report anything that ran."""
    async_playwright = playwright_or_skip()
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception as exc:
            pytest.skip(f"chromium unavailable: {exc}")
        page = await browser.new_page()
        dialogs, errors = [], []
        page.on("dialog", lambda d: (dialogs.append(d.message), asyncio.ensure_future(d.dismiss())))
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.add_init_script("window.__xss = 0")
        await page.goto(url)
        await page.wait_for_function(
            f"document.querySelectorAll('#tree-pane .box[data-id]').length >= {expect_boxes}",
            timeout=20000)
        await page.click("#expand-all")
        boxes = page.locator("#tree-pane .box[data-id]")
        n = await boxes.count()
        for i in range(n):  # a click re-renders the tree: locate each time
            await boxes.nth(i).click()
            await page.wait_for_timeout(30)
        await page.wait_for_timeout(300)
        found = await page.evaluate("""() => ({
            xss: window.__xss,
            injected: document.querySelectorAll(
              'img[src="x"], svg, iframe, textarea, details, #tree-pane style, #detail-pane style,'
              + ' #tree-pane a[href^="javascript"], #detail-pane a[href^="javascript"]').length,
            handlers: [...document.querySelectorAll('#tree-pane *, #detail-pane *')]
              .filter(e => [...e.attributes].some(a => a.name.startsWith('on'))).length,
            text: document.body.innerText,
            hidden: getComputedStyle(document.getElementById('tree-pane')).display,
        })""")
        await browser.close()
    return {**found, "boxes": n, "dialogs": dialogs, "errors": errors}


def assert_inert(found: dict, expect_boxes: int):
    assert found["xss"] == 0, f"payload ran: window.__xss = {found['xss']}"
    assert not found["dialogs"], found["dialogs"]
    assert found["injected"] == 0 and found["handlers"] == 0
    assert found["hidden"] != "none"
    assert found["boxes"] >= expect_boxes
    assert not found["errors"], found["errors"]
    for p in PAYLOADS[:5]:  # shown as text, verbatim
        assert p.split(">")[0][:20] in found["text"]


async def test_live_viewer_shows_hostile_text_as_text(kind, tmp_path, fake_llm):
    threads = ["t"] if kind == "postgres" else None
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t", viewer_port=0,
                                    viewer_threads=threads)
    try:
        await seed(chat)
        await chat.start_viewer()
        found = await exercise_page(chat.viewer_url + "/", 2 * len(PAYLOADS))
        assert_inert(found, 2 * len(PAYLOADS))
    finally:
        await cleanup()


async def test_static_export_renders(tmp_path, fake_llm):
    """BUG-8 (fixed): the exported page shows the thread."""
    chat, cleanup = await make_chat("sqlite", tmp_path, thread_id="t")
    try:
        await chat.add_message("How do I build an index in Postgres?", "CREATE INDEX.")
        out = tmp_path / "export.html"
        await chat.export_viewer_html(out)
        found = await exercise_page(out.as_uri(), 2)
        assert found["boxes"] == 2
    finally:
        await cleanup()


async def test_static_export_shows_hostile_text_as_text(tmp_path, fake_llm):
    """Escaping in static mode, '<!--<script>' included (BUG-7, fixed)."""
    payloads = PAYLOADS
    chat, cleanup = await make_chat("sqlite", tmp_path, thread_id="t")
    try:
        await seed(chat, payloads=payloads)
        out = tmp_path / "export.html"
        await chat.export_viewer_html(out)
        found = await exercise_page(out.as_uri(), 2 * len(payloads))
        assert_inert(found, 2 * len(payloads))
    finally:
        await cleanup()


async def test_static_export_json_survives_an_html5_parser(tmp_path, fake_llm):
    payloads = PAYLOADS
    html5lib = pytest.importorskip("html5lib")
    chat, cleanup = await make_chat("sqlite", tmp_path, thread_id="t")
    try:
        await seed(chat, payloads=payloads)
        out = tmp_path / "export.html"
        await chat.export_viewer_html(out)
        doc = html5lib.parse(out.read_text("utf-8"), namespaceHTMLElements=False)
        scripts = doc.findall(".//script")
        data = [s for s in scripts if s.get("id") == "snapshot"]
        assert len(data) == 1
        snap = json.loads(data[0].text)
        assert snap == await chat.store.load("t")
        # nothing after the data block was swallowed into it
        assert any(s.get("id") != "snapshot" for s in scripts)
        assert doc.find(".//body") is not None
    finally:
        await cleanup()


async def test_json_api_is_json(kind, tmp_path, fake_llm):
    """The API returns hostile text as JSON strings, with a JSON content type."""
    from test_chat_and_viewer import asgi_get

    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    try:
        await seed(chat)
        app = chat.viewer_app(threads=["t"])
        status, headers, body = await asgi_get(app, "/api/tree")
        assert status == 200 and headers["content-type"] == "application/json"
        texts = {n["content"] for n in json.loads(body)["trees"][0]["nodes"]}
        assert {f"Q{i} {p}" for i, p in enumerate(PAYLOADS)} <= texts
    finally:
        await cleanup()


# ------------------------------------------------------------ ETag

async def test_etag_contract_under_load(kind, tmp_path, fake_llm):
    """Two app instances on one database, 16 pollers, one writer."""
    from test_chat_and_viewer import asgi_get

    a, c1 = await make_chat(kind, tmp_path, thread_id="t")
    b, c2 = await make_chat(kind, tmp_path, thread_id="t",
                            schema=a.store.schema if kind == "postgres" else None)
    if kind == "sqlite":
        from branchy.stores import SQLiteStore
        b.store = SQLiteStore(a.store.path)
    try:
        await a.add_message("How do I build an index in Postgres?", "CREATE INDEX.")
        apps = [a.viewer_app(threads=["t"]), b.viewer_app(threads=["t"])]

        async def etag(app, inm=None):
            hdrs = [("if-none-match", inm)] if inm else []
            status, headers, body = await asgi_get(app, "/api/tree", headers=hdrs)
            assert status in (200, 304), status
            return status, headers["etag"], body

        # no writes: the same ETag, everywhere, and 304 for it
        tags = {(await etag(apps[i % 2]))[1] for i in range(20)}
        assert len(tags) == 1
        tag = tags.pop()
        assert (await etag(apps[1], tag))[0] == 304
        # every write changes it, and the two instances agree
        seen = {tag}
        for i in range(25):
            await a.add_message(f"And a partial index {i}?", "Add a WHERE clause.")
            s0, t0, _ = await etag(apps[0])
            s1, t1, _ = await etag(apps[1])
            assert t0 == t1 and t0 not in seen
            seen.add(t0)
        # pollers while writing: no errors; after writes stop every poller converges
        stop = asyncio.Event()
        last: dict[int, str | None] = {}
        polls = 0

        async def poller(k):
            nonlocal polls
            inm = None
            while not stop.is_set():
                st, t, _ = await etag(apps[k % 2], inm)
                inm = t
                polls += 1
                await asyncio.sleep(0)
            st, t, body = await etag(apps[k % 2], inm)
            if st == 200:
                last[k] = json.loads(body)["trees"][0]["version"]
            else:
                last[k] = "304"

        async def writer():
            for i in range(20):
                await b.add_message(f"Does index {i} lock the table?", "Use CONCURRENTLY.")
            stop.set()

        await asyncio.wait_for(asyncio.gather(writer(), *(poller(k) for k in range(16))), 300)
        final = (await a.store.load("t"))["version"]
        _, final_tag, _ = await etag(apps[0])
        for k in range(16):  # each poller's last answer is the final state (or 304 on it)
            st, t, _ = await etag(apps[k % 2], final_tag)
            assert st == 304
        assert polls > 50 and all(v in (final, "304") for v in last.values()), last
    finally:
        await c1()
        await c2()


# ------------------------------------------------------------ thread filter

@pytest.mark.skipif(not PG_DSN, reason="needs Postgres")
async def test_thread_filter_never_serves_other_threads(tmp_path, fake_llm):
    from test_chat_and_viewer import asgi_get

    chat, cleanup = await make_chat("postgres", tmp_path, thread_id="shown")
    try:
        await chat.add_message("public question", "public answer", thread_id="shown",
                               message_id="s1")
        await chat.add_message("secret question", "secret answer", thread_id="hidden",
                               message_id="h1")
        hidden = await chat.store.load("hidden")
        h_ids = [n["message_id"] for n in hidden["nodes"]]
        app = chat.viewer_app(threads=["shown"])
        _, _, body = await asgi_get(app, "/api/tree")
        assert b"secret" not in body and b"public" in body
        probes = [f"thread=hidden&id={i}" for i in h_ids] + [
            f"thread=shown&id={i}" for i in h_ids] + [
            "thread=HIDDEN&id=h1", "thread=hidden%20&id=h1", "thread=hidden%00&id=h1",
            "thread=shown&thread=hidden&id=h1", "thread=hidden&thread=shown&id=h1",
            "thread=shown,hidden&id=h1", "thread=%68idden&id=h1",
            "thread=hidden'%20OR%20'1'='1&id=h1", "thread=*&id=h1", "id=h1", "thread=&id=h1"]
        for q in probes:
            status, _, body = await asgi_get(app, "/api/node", q)
            assert b"secret" not in body, q
            assert status == 404, (q, status)
        for path in ("/api/trees", "/api/tree?thread=hidden", "/../api/tree", "//api/tree"):
            status, _, body = await asgi_get(app, path.split("?")[0],
                                             path.split("?")[1] if "?" in path else "")
            assert b"secret" not in body, path
    finally:
        await cleanup()


def test_payloads_are_hostile():
    """Guard: the payload list keeps its script-bearing entries."""
    assert sum(bool(re.search(r"__xss", p)) for p in PAYLOADS) >= 14
