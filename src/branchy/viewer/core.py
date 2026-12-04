from __future__ import annotations

import asyncio
import json
import uuid
from typing import Awaitable, Callable, Optional
from urllib.parse import parse_qs

from .page import HTML

_REFRESH_PLACEHOLDER = "__REFRESH_SECONDS__"
_NEW_CONVERSATION = "(none: this message started a new topic)"


def _normalise(snapshot: dict) -> dict:
    """Accept either a single schema-1 tree snapshot or {"trees": [...]} and
    return the multi-tree form."""
    trees = snapshot["trees"] if "trees" in snapshot else [snapshot]
    out = []
    for t in trees:
        tree = dict(t)
        tid = tree.get("thread_id") or tree.get("tree_id") or "default"
        tree["thread_id"] = tree["tree_id"] = tid
        out.append(tree)
    return {"schema": 1, "trees": out}


def _subtree(nodes: dict, node_id: str) -> dict:
    """Nested dict of a node and all descendants."""
    node = nodes[node_id]
    return {
        "id": node["message_id"],
        "type": node["node_type"],
        "content": node["content"],
        "tentative": node.get("tentative", False),
        "children": [
            _subtree(nodes, cid) for cid in node.get("child_message_ids", [])
            if cid in nodes
        ],
    }


def _node_detail(multi: dict, thread_id: str, node_id: str) -> Optional[dict]:
    """The /api/node payload for one node of one thread (message ids are
    unique only within a thread), from a normalised snapshot."""
    tree = next((t for t in multi.get("trees", []) if t["thread_id"] == thread_id),
                None)
    if tree is None:
        return None
    nodes = {n["message_id"]: n for n in tree.get("nodes", [])}
    node = nodes.get(node_id)
    if node is None:
        return None
    stickers_list = tree.get("stickers", [])

    path = []
    current = node
    while current is not None:
        path.insert(
            0,
            {
                "id": current["message_id"],
                "type": current["node_type"],
                "content": current["content"],
            },
        )
        current = nodes.get(current["parent_message_id"])

    stickers = {s["root_id"]: s for s in stickers_list}
    root = path[0]["id"] if path else None
    sticker = stickers.get(root)

    history = _NEW_CONVERSATION
    if node["node_type"] == "user" and node["parent_message_id"] in nodes:
        parent_path = []
        current = nodes[node["parent_message_id"]]
        while current is not None:
            parent_path.insert(0, current)
            current = nodes.get(current["parent_message_id"])
        history = "\n".join(
            f"{'User' if n['node_type'] == 'user' else 'Assistant'}: {n['content']}"
            for n in parent_path
        )

    return {
        "node": node,
        "thread_id": thread_id,
        "tree_id": thread_id,
        "path_to_root": path,
        "sticker": sticker,
        "history": history,
        "subtree": _subtree(nodes, node_id),
    }


def render_static_html(snapshot: dict) -> str:
    """The viewer page with the snapshot inlined; no fetches at runtime."""
    return HTML.replace(
        "</body>",
        '<script id="snapshot" type="application/json">'
        + json.dumps(snapshot).replace("</", "<\\/")
        + "</script>\n</body>",
    ).replace(_REFRESH_PLACEHOLDER, "0")


Provider = Callable[[], Awaitable]


class ViewerCore:
    """Framework-neutral request handling shared by every viewer front-end.

    Paths are relative to the mount point: front-ends strip any prefix before
    calling handle(). Providers are async callables; JSON encoding runs in the
    executor.

    Routes: "/" (the page), "/api/tree" (every thread the providers give),
    "/api/node?thread=<thread_id>&id=<message_id>".
    """

    def __init__(
        self,
        snapshot_provider: Provider,
        refresh_seconds: int = 2,
        version_provider: Optional[Callable[[], Awaitable[int]]] = None,
        thread_provider: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None,
    ) -> None:
        """version_provider: a cheap read of the summed thread versions (the
        same number the ETag is built from). With it, an unchanged snapshot is
        answered with 304 without loading anything.
        thread_provider: loads one thread for /api/node; without it, the node
        is looked up in the full snapshot."""
        self.snapshot_provider = snapshot_provider
        self.version_provider = version_provider
        self.thread_provider = thread_provider
        self._instance = uuid.uuid4().hex[:12]
        self.page = HTML.replace(_REFRESH_PLACEHOLDER, str(refresh_seconds)).encode()

    async def handle(
        self,
        method: str,
        path: str,
        if_none_match: Optional[str] = None,
        query: str = "",
    ) -> tuple[int, dict, bytes]:
        """(status, headers, body) for a mount-relative path."""
        method = method.upper()
        if method not in ("GET", "HEAD"):
            return 405, {"content-type": "text/plain"}, b"method not allowed"
        head = method == "HEAD"
        loop = asyncio.get_running_loop()

        if path in ("", "/"):
            return self._respond(
                200,
                {"content-type": "text/html; charset=utf-8",
                 "cache-control": "no-store"},
                self.page, head)
        if path in ("/api/tree", "/api/trees"):
            if if_none_match and self.version_provider is not None:
                # check before loading: the poll is almost always "no change"
                etag = f'"{self._instance}-{await self.version_provider()}"'
                if if_none_match == etag:
                    return 304, {"cache-control": "no-store", "etag": etag}, b""
            raw = await self.snapshot_provider()
            snapshot, body = await loop.run_in_executor(None, _encode_snapshot, raw)
            # instance token: versions restart at 0 when the process restarts
            # (or the database is reset), so a bare version could falsely
            # match an old tab's ETag and leave it stale with a 304.
            etag = f'"{self._instance}-{sum(t.get("version", 0) for t in snapshot["trees"])}"'
            headers = {"content-type": "application/json",
                       "cache-control": "no-store", "etag": etag}
            if if_none_match == etag:
                return 304, headers, b""
            return self._respond(200, headers, body, head)
        if path == "/api/node":
            params = parse_qs(query)
            thread_id = (params.get("thread") or [""])[0]
            node_id = (params.get("id") or [""])[0]
            detail = None
            if thread_id and node_id:
                if self.thread_provider is not None:
                    snap = await self.thread_provider(thread_id)
                    multi = _normalise(snap) if snap else {"trees": []}
                else:
                    multi = _normalise(await self.snapshot_provider())
                detail = _node_detail(multi, thread_id, node_id)
            if detail is None:
                return self._respond(
                    404, {"content-type": "application/json"},
                    json.dumps({"error": "node not found"}).encode(), head)
            body = await loop.run_in_executor(None, lambda: json.dumps(detail).encode())
            return self._respond(
                200, {"content-type": "application/json", "cache-control": "no-store"},
                body, head)
        return self._respond(404, {"content-type": "text/plain"}, b"not found", head)

    @staticmethod
    def _respond(
        status: int, headers: dict, body: bytes, head_only: bool
    ) -> tuple[int, dict, bytes]:
        headers = dict(headers)
        headers["content-length"] = str(len(body))
        return status, headers, b"" if head_only else body


def _encode_snapshot(raw: dict) -> tuple[dict, bytes]:
    snapshot = _normalise(raw)
    return snapshot, json.dumps(snapshot).encode()
