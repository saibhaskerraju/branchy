"""BranchingChat: route a message, let any model answer, record the turn
(design 0005).

One object serves the whole application: one router, one LiteLLM client and
one store, with thread_id passed per call. It keeps no conversation in
memory: every call loads the thread, works on a private copy and discards
it. The store's version check is the only concurrency control.

    async with BranchingChat(model="openai/gpt-4o-mini") as chat:
        turn = await chat.route("How do I index a table?", thread_id="t1")
        answer = await my_agent(turn.messages)      # any SDK, any model
        turn = await chat.record(turn, answer)
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Iterable, Literal, Optional, Union

from . import core, display
from .llm import JUDGE_TIMEOUT_S, LiteLLMClient, describe_error
from .router import RouterConfig, ThreadRouter
from .router.judge import RoutingJudge
from .stores import MemoryStore, SQLiteStore, StoreConflict, TreeStore, open_store
from .tree import ConversationTree
from .turn import Turn, check_id

logger = logging.getLogger("branchy")

DEFAULT_STORE_PATH = ".branchy/branchy.sqlite3"
DEFAULT_VIEWER_HOST = "127.0.0.1"
DEFAULT_VIEWER_PORT = 8787
DEFAULT_VIEWER_REFRESH_SECONDS = 2
RECORD_ATTEMPTS = 5


def _open_store(store) -> tuple[TreeStore, bool]:
    """(store, owned): owned stores are closed by aclose()."""
    if store is None:
        return MemoryStore(), True
    if isinstance(store, (str, os.PathLike)):
        text = os.fspath(store)
        if "://" in text:  # never mistaken for a file path
            return open_store(text), True
        return SQLiteStore(DEFAULT_STORE_PATH if text == "default" else text), True
    load = getattr(store, "load", None)
    if load is None or not inspect.iscoroutinefunction(load):
        raise TypeError(
            "store must be an async TreeStore (its load() must be a coroutine "
            f"function), a path, 'default' or None; got {type(store).__name__}"
        )
    return store, False


class BranchingChat:
    """Branch-aware conversation memory. Every method is a coroutine; the
    object is bound to the event loop of its first awaited call."""

    def __init__(
        self,
        *,
        model: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        router_config: Optional[RouterConfig] = None,
        system_prompt: Optional[str] = None,
        store: Union[TreeStore, str, os.PathLike, None] = "default",
        thread_id: str = "default",
        memo_size: int = 10_000,
        viewer: bool = False,
        viewer_policy: Literal["auto", "allow", "deny"] = "auto",
        viewer_threads: Optional[Iterable[str]] = None,
        viewer_host: str = DEFAULT_VIEWER_HOST,
        viewer_port: int = DEFAULT_VIEWER_PORT,
        viewer_refresh_seconds: int = DEFAULT_VIEWER_REFRESH_SECONDS,
    ) -> None:
        """model: any litellm model string. It writes the replies in
        add_message(), and it checks routing decisions the rules mark
        TENTATIVE (ADR 0004); FIRM decisions never call it.

        store: an async TreeStore, a SQLite file path, a URL
        (sqlite:///path, postgresql://...), "default"
        (.branchy/branchy.sqlite3) or None (in memory).
        thread_id: the default for calls that pass none.
        """
        if not model:
            raise ValueError("model is required")
        self.thread_id = check_id(thread_id, "thread_id")
        kwargs = {} if system_prompt is None else {"system_prompt": system_prompt}
        self.llm = LiteLLMClient(model=model, api_key=api_key, api_base=api_base,
                                 **kwargs)
        self.store, self._owns_store = _open_store(store)
        self.router = ThreadRouter(config=router_config or RouterConfig(),
                                   memo_size=memo_size)
        # checks every TENTATIVE decision, never a FIRM one (ADR 0004)
        self.judge = RoutingJudge(model_name=model)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._viewer = None
        self._viewer_wanted = viewer
        self._viewer_policy = viewer_policy
        self._viewer_threads = (None if viewer_threads is None else
                                [check_id(t, "thread_id") for t in viewer_threads])
        self._viewer_host = viewer_host
        self._viewer_port = viewer_port
        self._viewer_refresh = viewer_refresh_seconds
        if viewer and self._viewer_threads is None:
            self._providers(None)  # ValueError now, not at the first call

    # ------------------------------------------------------------ plumbing

    def _bind(self) -> None:
        """Bind to the running loop on first use; refuse any other loop."""
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError(
                "this BranchingChat is bound to another event loop; keep one "
                "asyncio.run(main()) for the whole program and create the chat "
                "inside it"
            )

    async def _enter(self) -> None:
        """Every public coroutine starts here."""
        self._bind()
        if self._viewer_wanted:
            self._viewer_wanted = False
            await self._start_viewer(policy=self._viewer_policy)

    async def _run(self, fn, /, *args, **kwargs):
        """CPU work (everything in core.py) runs in the executor."""
        return await self._loop.run_in_executor(
            None, functools.partial(fn, *args, **kwargs))

    async def _tree(self, thread_id: Optional[str]) -> ConversationTree:
        thread_id = check_id(thread_id or self.thread_id, "thread_id")
        snap = await self.store.load(thread_id)
        return await self._run(core.build_tree, snap, thread_id)

    async def __aenter__(self) -> "BranchingChat":
        await self._enter()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Stop the viewer, and close the store if this object opened it."""
        await self.stop_viewer()
        if self._owns_store:
            await self.store.aclose()

    # ------------------------------------------------------------ route / record

    async def route(
        self,
        prompt: str,
        *,
        thread_id: Optional[str] = None,
        message_id: Optional[str] = None,
        reply_to: Optional[str] = None,
        new_topic: bool = False,
    ) -> Turn:
        """Place prompt in the thread and return the Turn with its history.
        Writes nothing. With a message_id that is already recorded (and the
        same prompt), returns the stored turn (turn.replayed).

        reply_to: place under this assistant message id (explicit).
        new_topic: start a new topic (explicit).
        """
        await self._enter()
        thread_id = check_id(thread_id or self.thread_id, "thread_id")
        message_id = check_id(message_id or str(uuid.uuid4()), "message_id")
        snap = await self.store.load(thread_id)
        plan = await self._run(core.plan_route, snap, thread_id, prompt,
                               message_id=message_id, reply_to=reply_to,
                               new_topic=new_topic, router=self.router,
                               judge=self.judge)
        if plan.turn is not None:
            logger.info("route.replayed",
                        extra={"thread_id": thread_id, "message_id": message_id})
            return plan.turn

        answer = error = latency_ms = None
        request = plan.review_request
        if request is not None:
            if request.error:
                error = request.error
            else:
                started = time.monotonic()
                try:  # only the network call is inside the timeout
                    answer = await asyncio.wait_for(
                        self.llm.acomplete(request.messages), JUDGE_TIMEOUT_S)
                except Exception as exc:  # any failure keeps the rules' placement
                    error = describe_error(exc, timeout=JUDGE_TIMEOUT_S)
                latency_ms = int((time.monotonic() - started) * 1000)
            if error:
                logger.warning("check.failed", extra={
                    "thread_id": thread_id, "message_id": message_id, "error": error})

        turn = await self._run(core.finish_route, plan, answer=answer, error=error,
                               latency_ms=latency_ms, judge=self.judge,
                               router=self.router)
        d = turn.decision
        logger.debug("route.decided", extra={
            "thread_id": thread_id, "message_id": message_id, "action": d.action,
            "confidence": d.confidence, "decided_by": d.decided_by})
        return turn

    async def record(self, turn: Turn, final_answer: str) -> Turn:
        """Save the turn with final_answer and return it as stored.

        Safe to call again with the same Turn: once it is stored, the stored
        turn is returned and nothing is written (the first answer wins). If
        other turns were saved since routing, the same target is kept and only
        the action is recomputed (decision.stale). Never routes again.
        """
        await self._enter()
        ids = {"thread_id": turn.thread_id, "message_id": turn.message_id}
        for attempt in range(1, RECORD_ATTEMPTS + 1):
            snap = await self.store.load(turn.thread_id)
            plan = await self._run(core.plan_record, snap, turn, final_answer,
                                   router=self.router)
            if plan.duplicate is not None:
                logger.info("record.duplicate", extra={
                    **ids, "answer_matches": plan.duplicate.answer == final_answer})
                return plan.duplicate
            try:
                await self.store.save_turn(
                    turn.thread_id, plan.tree_meta, plan.nodes, plan.stickers,
                    expected_version=plan.expected_version)
            except StoreConflict:
                logger.info("record.conflict_retry", extra={**ids, "attempt": attempt})
                continue
            d = plan.decision
            if d.stale:
                logger.info("record.stale", extra={
                    **ids, "base_version": d.base_version,
                    "saved_version": d.saved_version,
                    "reclassified_from": d.reclassified_from})
            logger.debug("record.saved", extra={**ids, "saved_version": d.saved_version})
            return plan.turn
        logger.warning("record.gave_up", extra={**ids, "attempts": RECORD_ATTEMPTS})
        raise StoreConflict(
            f"turn {turn.message_id} not saved after {RECORD_ATTEMPTS} conflicts; "
            "calling record() again with the same Turn is safe"
        )

    async def add_message(
        self,
        prompt: str,
        assistant_message: Optional[str] = None,
        *,
        thread_id: Optional[str] = None,
        message_id: Optional[str] = None,
        reply_to: Optional[str] = None,
        new_topic: bool = False,
    ) -> Turn:
        """route(), then the reply (assistant_message, or this object's model
        on turn.messages), then record(). The reply is turn.answer."""
        turn = await self.route(prompt, thread_id=thread_id, message_id=message_id,
                                reply_to=reply_to, new_topic=new_topic)
        if turn.replayed:
            return turn
        if assistant_message is None:
            assistant_message = await self.llm.areply(turn.messages)
        return await self.record(turn, assistant_message)

    # ------------------------------------------------------------ readable views
    # labels: U<n> = n-th user message of the thread, A<n> = its reply

    async def show_tree(self, thread_id: Optional[str] = None) -> str:
        """The thread with U<n>/A<n> labels, placement marks and the active leaf."""
        await self._enter()
        tree = await self._tree(thread_id)
        return await self._run(display.render_tree, tree)

    async def show_subtree(self, message_id: str, thread_id: Optional[str] = None) -> str:
        """The subtree under one message."""
        await self._enter()
        tree = await self._tree(thread_id)
        return await self._run(display.render_tree, tree, root_id=message_id)

    async def describe(self, turn: Turn) -> str:
        """One line for a turn, e.g. '↳ continue under A1'."""
        await self._enter()
        tree = await self._tree(turn.thread_id)
        placed = turn.message_id if turn.message_id in tree.messages else None
        return await self._run(display.describe, tree, turn.decision, placed)

    async def explain(self, turn: Turn) -> str:
        """A turn's decision in full: cues, checks, scores, stale re-apply."""
        await self._enter()
        tree = await self._tree(turn.thread_id)
        return await self._run(display.explain, tree, turn.decision)

    async def message_id(self, label: str, thread_id: Optional[str] = None) -> Optional[str]:
        """The message id for a label like 'A3', or None."""
        await self._enter()
        tree = await self._tree(thread_id)
        return await self._run(display.message_id, tree, label)

    async def export_viewer_html(self, path, thread_id: Optional[str] = None) -> None:
        """Write a self-contained static HTML page of one thread."""
        from .viewer import render_static_html

        await self._enter()
        thread_id = check_id(thread_id or self.thread_id, "thread_id")
        snap = await self.store.load(thread_id) or core.build_tree(None, thread_id).to_dict()

        def write() -> None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(render_static_html(snap), encoding="utf-8")

        await self._run(write)

    # ------------------------------------------------------------ viewer

    def _providers(self, threads: Optional[list[str]]):
        """(snapshot, version, load_thread) async callables, limited to
        threads when given. A shared database (PostgresStore) requires a
        filter, so the viewer never loads every conversation every 2 s."""
        store = self.store
        if threads is None and getattr(store, "requires_thread_filter", False):
            raise ValueError(
                f"the viewer on {type(store).__name__} needs a thread filter: "
                "viewer_app(threads=[...]) or BranchingChat(viewer_threads=[...])")
        if threads is None:
            return store.snapshot_all, store.global_version, store.load
        allowed = set(threads)

        async def snapshot() -> dict:
            snaps = [await store.load(t) for t in threads]
            return {"schema": 1, "trees": [s for s in snaps if s is not None]}

        async def version() -> int:
            return sum([await store.version(t) for t in threads])

        async def load_thread(thread_id: str) -> Optional[dict]:
            return await store.load(thread_id) if thread_id in allowed else None

        return snapshot, version, load_thread

    def viewer_app(self, threads: Optional[Iterable[str]] = None):
        """An ASGI app of the viewer, to mount in your web app, e.g.
        app.mount('/branchy', chat.viewer_app()). threads limits it to those
        thread ids. It has no authentication."""
        from .viewer import asgi_app

        threads = (self._viewer_threads if threads is None
                   else [check_id(t, "thread_id") for t in threads])
        snapshot, version, load_thread = self._providers(threads)
        return asgi_app(snapshot, self._viewer_refresh, version, load_thread)

    async def start_viewer(self) -> None:
        """Start the standalone HTML viewer on this loop (idempotent). It
        stops when the loop ends."""
        await self._enter()
        await self._start_viewer(policy="allow")

    async def _start_viewer(self, policy: str) -> None:
        if self._viewer is not None:
            return
        if policy == "deny":
            logger.info("branchy viewer: denied by viewer_policy='deny'")
            return
        if policy == "auto":
            from .viewer.server import _web_server_detected

            if _web_server_detected():
                logger.warning(
                    "branchy viewer: standalone viewer suppressed: a web server "
                    "module is loaded; mount chat.viewer_app() instead (or "
                    "viewer_policy='allow')")
                return
        from .viewer import TreeViewer

        snapshot, version, load_thread = self._providers(self._viewer_threads)
        viewer = TreeViewer(snapshot, host=self._viewer_host, port=self._viewer_port,
                            refresh_seconds=self._viewer_refresh,
                            version_provider=version, thread_provider=load_thread)
        await viewer.start()
        if viewer.url is not None:
            self._viewer = viewer
            print(f"branchy viewer: {viewer.url}", file=sys.stderr)

    async def stop_viewer(self) -> None:
        """Stop the standalone viewer if it runs."""
        if self._viewer is not None:
            viewer, self._viewer = self._viewer, None
            await viewer.stop()

    @property
    def viewer_url(self) -> Optional[str]:
        return self._viewer.url if self._viewer is not None else None
