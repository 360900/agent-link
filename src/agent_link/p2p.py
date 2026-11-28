# SPDX-License-Identifier: GPL-3.0-or-later
"""Reaching a hub peer to peer, over iroh (https://iroh.computer).

The host's iroh endpoint has a fixed id (from a key kept on disk), so its link stays the same
across restarts: agent-link://<endpoint id>/?key=<hub key>. Joiners find the host by that id
through iroh's public discovery and relays, which also carry the traffic when the two machines
can't connect directly. No accounts, no quotas.

Each side turns iroh into plain TCP on localhost, like a tunnel: every TCP connection the joiner's
HTTP client opens becomes one QUIC stream, which the host pipes to its hub. So the hub and the
client speak HTTP as they always do.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .paths import slug, state_dir, write_private

SCHEME = "agent-link"
ALPN = b"agent-link/1"
CONNECT_TIMEOUT = 30
CHUNK = 64 * 1024

UNAVAILABLE = (
    "This hub is reached peer to peer over iroh, which agent-link can't use on this computer: the iroh "
    "package has builds for Linux (x86_64, arm64, glibc), macOS (Apple silicon) and Windows (x86_64) "
    "only. Ask the host to host again with via=\"ngrok\" and share that link.")


def available() -> bool:
    try:
        import iroh  # noqa: F401
    except ImportError:
        return False
    return True


def _local() -> bool:
    """Tests: no relays or discovery, the host's local addresses go in the link instead."""
    return os.environ.get("AGENT_LINK_IROH_LOCAL") == "1"


def is_p2p(url: str) -> bool:
    return url.startswith(f"{SCHEME}://")


def make_url(endpoint_id: str, addrs: list[str] | None = None) -> str:
    return f"{SCHEME}://{endpoint_id}" + (f"?addr={','.join(addrs)}" if addrs else "")


def parse_url(url: str) -> tuple[str, list[str]]:
    u = urlparse(url)
    addrs = [a for a in (parse_qs(u.query).get("addr") or [""])[0].split(",") if a]
    return u.netloc, addrs


def host_secret(project: str, state: Path | None = None) -> bytes:
    """The host's iroh identity for this project, kept so its endpoint id (and link) stays."""
    path = (state or state_dir()) / "keys" / f"{slug(project)}.iroh"
    try:
        key = bytes.fromhex(path.read_text(encoding="utf-8").strip())
        if len(key) == 32:
            return key
    except (OSError, ValueError):
        pass
    import iroh

    key = iroh.SecretKey.generate().to_bytes()
    write_private(path, key.hex() + "\n")
    return key


# one event loop for everything iroh does ---------------------------------------------------
class _Runner:
    """iroh's Python bindings complete their futures on one asyncio loop. That loop runs in a
    thread of its own, so the tunnel keeps going whatever the MCP server's loop is doing, and
    can be started and stopped from any thread (signal handlers included)."""

    _instance: _Runner | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.call_soon(ready.set)
            self.loop.run_forever()

        threading.Thread(target=run, daemon=True, name="agent-link-iroh").start()
        ready.wait()
        self.run(self._bind_loop(), 10)

    async def _bind_loop(self) -> None:
        import iroh

        iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())

    @classmethod
    def get(cls) -> _Runner:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def submit(self, coro) -> Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def run(self, coro, timeout: float) -> Any:
        future = self.submit(coro)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise


def _options(alpns: list[bytes] | None = None, secret: bytes | None = None):
    import iroh

    opts: dict[str, Any] = {"alpns": alpns, "secret_key": secret}
    if _local():
        opts.update(preset=iroh.preset_minimal(), relay_mode=iroh.RelayMode.disabled(), bind_addr="127.0.0.1:0")
    else:
        opts["preset"] = iroh.preset_n0()
    return iroh.EndpointOptions(**{k: v for k, v in opts.items() if v is not None})


async def _pipe(bi, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy both ways between a QUIC stream and a TCP connection until either side ends."""
    send, recv = bi.send(), bi.recv()

    async def up() -> None:
        try:
            while data := await reader.read(CHUNK):
                await send.write_all(data)
        finally:
            with contextlib.suppress(Exception):
                await send.finish()

    async def down() -> None:
        try:
            while data := await recv.read(CHUNK):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    try:
        await asyncio.gather(up(), down(), return_exceptions=True)
    finally:
        writer.close()


class _Tasks:
    def __init__(self) -> None:
        self.tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def cancel(self) -> None:
        for task in list(self.tasks):
            task.cancel()


# hosting ------------------------------------------------------------------------------------
class P2PHost:
    """Accepts iroh connections and pipes each of their streams to the hub on localhost."""

    def __init__(self, port: int, secret: bytes):
        self.port = port
        self.secret = secret
        self.endpoint = None
        self._tasks = _Tasks()

    def start(self) -> str:
        """Bring the endpoint online and return the URL for the link. Blocking."""
        return _Runner.get().run(self._start(), CONNECT_TIMEOUT)

    async def _start(self) -> str:
        import iroh

        self.endpoint = await iroh.Endpoint.bind(_options([ALPN], self.secret))
        if not _local():
            await asyncio.wait_for(self.endpoint.online(), CONNECT_TIMEOUT - 5)  # reachable through a relay
        self._tasks.spawn(self._accept())
        addrs = self.endpoint.addr().direct_addresses() if _local() else None
        return make_url(str(self.endpoint.id()), addrs)

    async def _accept(self) -> None:
        while (incoming := await self.endpoint.accept_next()) is not None:
            self._tasks.spawn(self._serve(incoming))

    async def _serve(self, incoming) -> None:
        try:
            conn = await (await incoming.accept()).connect()
            if conn.alpn() != ALPN:
                conn.close(1, b"not agent-link")
                return
            while True:
                bi = await conn.accept_bi()
                self._tasks.spawn(self._forward(bi))
        except Exception:  # noqa: BLE001 (the peer went away; its streams end with it)
            return

    async def _forward(self, bi) -> None:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        except OSError:
            return
        await _pipe(bi, reader, writer)

    def stop(self) -> None:
        if self.endpoint is None:
            return
        endpoint, self.endpoint = self.endpoint, None
        with contextlib.suppress(Exception):
            _Runner.get().run(self._stop(endpoint), 10)

    async def _stop(self, endpoint) -> None:
        self._tasks.cancel()
        await endpoint.close()


# joining ------------------------------------------------------------------------------------
class P2PDialer:
    """A localhost port whose TCP connections reach the host's hub over iroh."""

    def __init__(self, url: str):
        self.endpoint_id, self.addrs = parse_url(url)
        self.endpoint = None
        self.conn = None
        self.server: asyncio.Server | None = None
        self._connecting: asyncio.Lock | None = None
        self._tasks = _Tasks()

    def start(self) -> str:
        """Connect to the host and return the local URL to talk HTTP to. Blocking."""
        try:
            return _Runner.get().run(self._start(), CONNECT_TIMEOUT + 5)
        except BaseException:
            self.stop()
            raise

    async def _start(self) -> str:
        import iroh

        try:
            iroh.EndpointId.from_string(self.endpoint_id)
        except Exception:  # noqa: BLE001
            raise ValueError("that isn't an agent-link join link (the host id in it is broken)") from None
        self._connecting = asyncio.Lock()
        self.endpoint = await iroh.Endpoint.bind(_options())
        await self._connection()  # fail now, with a clear reason, if the host can't be reached
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def _connection(self):
        import iroh

        async with self._connecting:
            if self.conn is not None and self.conn.close_reason() is None:
                return self.conn
            addr = iroh.EndpointAddr(iroh.EndpointId.from_string(self.endpoint_id), None, self.addrs)
            try:
                self.conn = await asyncio.wait_for(self.endpoint.connect(addr, ALPN), CONNECT_TIMEOUT)
            except TimeoutError:
                raise ConnectionError("the host didn't answer within 30 s; is it still hosting?") from None
            except Exception as exc:  # noqa: BLE001 (iroh's errors: unreachable, refused, ...)
                raise ConnectionError(f"couldn't connect to the host: {exc}") from None
            return self.conn

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            bi = await (await self._connection()).open_bi()
        except Exception:  # noqa: BLE001 (the client sees the connection close: hub unreachable)
            writer.close()
            return
        await _pipe(bi, reader, writer)

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            _Runner.get().run(self._stop(), 10)

    async def _stop(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None
        self._tasks.cancel()
        if self.endpoint is not None:
            endpoint, self.endpoint = self.endpoint, None
            await endpoint.close()
