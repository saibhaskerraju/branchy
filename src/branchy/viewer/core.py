from __future__ import annotations

import asyncio
import hashlib
import json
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


def _etag(data: bytes) -> str:
    """A quoted ETag from bytes: the same in every process."""
    return '"' + hashlib.sha256(data).hexdigest()[:24] + '"'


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
    """The viewer page with the snapshot inlined; no fetches at runtime.

    The data block goes before the page script, which reads it when it runs.
    In the JSON, <, > and & are written as \\u escapes, so no message text
    ("</script>", "<!--<script>") can change how the HTML parser reads the
    block; JSON.parse gives the same strings back.
    """
    data = (json.dumps(snapshot).replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026"))
    return HTML.replace(
        "</main>",
        '</main>\n<script id="snapshot" type="application/json">' + data + "</script>",
        1,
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
        version_provider: Optional[Callable[[], Awaitable[object]]] = None,
        thread_provider: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None,
    ) -> None:
        """version_provider: a cheap read that changes whenever the shown
        threads change (the stores' fingerprint()). The ETag is a hash of it,
        so every app instance gives the same ETag for the same data, and an
        unchanged snapshot is answered with 304 without loading anything.
        Without it, the ETag is a hash of the response body.
        thread_provider: loads one thread for /api/node; without it, the node
        is looked up in the full snapshot."""
        self.snapshot_provider = snapshot_provider
        self.version_provider = version_provider
        self.thread_provider = thread_provider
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
            etag = None
            if self.version_provider is not None:
                # read before the snapshot: if a save lands in between, the
                # snapshot is newer than the ETag and the next poll reloads.
                # Checked before loading: the poll is almost always "no change".
                etag = _etag(str(await self.version_provider()).encode())
                if if_none_match == etag:
                    return 304, {"cache-control": "no-store", "etag": etag}, b""
            raw = await self.snapshot_provider()
            snapshot, body = await loop.run_in_executor(None, _encode_snapshot, raw)
            if etag is None:
                etag = await loop.run_in_executor(None, _etag, body)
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
