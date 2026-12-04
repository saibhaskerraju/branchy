"""The standalone viewer: a minimal HTTP/1.1 GET server on asyncio, with no
threads and no dependencies (design 0005, §12)."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

from .core import ViewerCore

logger = logging.getLogger("branchy.viewer")

_LOOPBACK = ("127.0.0.1", "localhost", "::1")

# web servers whose process should mount chat.viewer_app() instead
_WEB_SERVERS = frozenset({"uvicorn", "hypercorn", "gunicorn", "daphne", "granian"})

_REASONS = {200: "OK", 304: "Not Modified", 307: "Temporary Redirect",
            400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
            500: "Internal Server Error"}


def _disabled() -> bool:
    """BRANCHY_VIEWER_DISABLE: the only env var the library itself reads; it
    can only turn things off. (The viewer CLI also reads BRANCHY_STORE.)"""
    return os.environ.get("BRANCHY_VIEWER_DISABLE", "").lower() in ("1", "true")


def _web_server_detected() -> bool:
    """True when a known web-server module is imported. (A running event loop
    is no sign of a web server: branchy is async-only, so one always runs.)"""
    return any(name in sys.modules for name in _WEB_SERVERS)


def _in_container() -> bool:
    """Best-effort container detection; never raises."""
    try:
        if os.path.exists("/.dockerenv"):
            return True
        with open("/proc/1/cgroup", "rb") as fh:
            data = fh.read()
        return any(tag in data for tag in (b"docker", b"kubepods", b"containerd"))
    except Exception:
        return False


class TreeViewer:
    """Serve a live HTML view of conversation threads, as a task on the
    current event loop. Never raises for bind problems: falls back to a free
    port, or stays stopped."""

    def __init__(
        self,
        snapshot_provider: Callable[[], Awaitable[dict]],
        host: str = "127.0.0.1",
        port: int = 8787,
        refresh_seconds: int = 2,
        version_provider: Optional[Callable[[], Awaitable[object]]] = None,
        thread_provider: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.refresh_seconds = refresh_seconds
        self._core = ViewerCore(snapshot_provider, refresh_seconds,
                                version_provider, thread_provider)
        self._server: Optional[asyncio.base_events.Server] = None

    @property
    def url(self) -> Optional[str]:
        if self._server is None or not self._server.sockets:
            return None
        return f"http://{self.host}:{self._server.sockets[0].getsockname()[1]}"

    async def start(self) -> None:
        """Bind and start serving (idempotent)."""
        if self._server is not None:
            return
        if _disabled():
            logger.warning("branchy viewer: disabled by BRANCHY_VIEWER_DISABLE")
            return
        try:
            self._server = await asyncio.start_server(
                self._serve, self.host, self.port, reuse_address=False)
        except OSError:
            try:
                self._server = await asyncio.start_server(self._serve, self.host, 0)
                logger.warning("branchy viewer: port %s busy, serving on %s",
                               self.port, self.url)
            except OSError as exc:
                logger.warning(
                    "branchy viewer: could not bind any port (%s); not started", exc)
                self._server = None
                return

        if self.host in _LOOPBACK and _in_container():
            port = self._server.sockets[0].getsockname()[1]
            logger.warning(
                "branchy viewer is bound to %s:%s inside a container and is "
                "NOT reachable from your host browser. Either mount it into "
                "your web app (app.mount('/branchy', chat.viewer_app())) or "
                "pass viewer_host='0.0.0.0' and publish the port in compose "
                "(ports: ['%s:%s']). The viewer has no authentication.",
                self.host, port, port, port)
        logger.info("branchy viewer: %s", self.url)

    async def serve_forever(self) -> None:
        """Serve until cancelled (for the CLI)."""
        if self._server is None:
            await self.start()
        if self._server is not None:
            await self._server.serve_forever()

    async def stop(self) -> None:
        if self._server is None:
            return
        server, self._server = self._server, None
        server.close()
        await server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        """One request per connection (Connection: close)."""
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 30)
                method, target, _ = line.decode("latin-1").split(" ", 2)
                headers: dict[str, str] = {}
                while True:
                    h = await asyncio.wait_for(reader.readline(), 30)
                    if h in (b"\r\n", b"\n", b""):
                        break
                    key, _, value = h.decode("latin-1").partition(":")
                    headers[key.strip().lower()] = value.strip()
            except (ValueError, asyncio.TimeoutError):
                status, out_headers, body = 400, {"content-type": "text/plain"}, b"bad request"
            else:
                parts = urlsplit(target)
                try:
                    status, out_headers, body = await self._core.handle(
                        method, parts.path or "/", headers.get("if-none-match"),
                        parts.query)
                except Exception:
                    logger.exception("branchy viewer: request failed")
                    status, out_headers, body = 500, {"content-type": "text/plain"}, b"error"
            out_headers = {**out_headers, "content-length": str(len(body)),
                           "connection": "close"}
            head = f"HTTP/1.1 {status} {_REASONS.get(status, '')}\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in out_headers.items()) + "\r\n"
            writer.write(head.encode("latin-1") + body)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
