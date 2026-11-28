# SPDX-License-Identifier: GPL-3.0-or-later
"""Talking to a hub from an agent's machine, and what that machine knows about its repo."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx2

from . import __version__
from .host import summary_store
from .hub import HEARTBEAT, MAX_STREAM, PROTOCOL
from .summary import SummaryStore, from_list


class NotConnected(Exception):
    pass


class HubUnreachable(Exception):
    pass


# git --------------------------------------------------------------------------------------
# No console window flashing up for every git call when the MCP client runs us without one.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def git(cwd: str, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              creationflags=_NO_WINDOW).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def repo_identity(cwd: str) -> str:
    """The repo as everyone would name it: its origin URL without scheme, user or .git (so
    https and ssh clones match), or the folder name without a remote."""
    url = git(cwd, "config", "--get", "remote.origin.url")
    if not url:
        top = git(cwd, "rev-parse", "--show-toplevel")
        return os.path.basename(top) if top else ""
    url = url.strip().removesuffix("/").removesuffix(".git")
    if "://" not in url and ":" in url:  # scp-like: git@host:owner/repo
        url = url.replace(":", "/", 1)
    url = url.split("://", 1)[-1]
    return url.split("@", 1)[-1].lower()


def default_name(cwd: str) -> str:
    return (git(cwd, "config", "user.name") or os.environ.get("USER") or os.environ.get("USERNAME")
            or socket.gethostname()).strip()[:40]


@dataclass
class Workspace:
    """The directory the agent works in."""

    cwd: str = field(default_factory=os.getcwd)

    @property
    def root(self) -> str:
        return os.path.realpath(git(self.cwd, "rev-parse", "--show-toplevel") or self.cwd)

    def presence(self) -> dict:
        return {"repo": repo_identity(self.cwd), "branch": git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD"),
                "commit": git(self.cwd, "rev-parse", "--short", "HEAD")}

    def relative(self, item: str) -> str:
        """A claimed path as the others see it: relative to the repo root, whatever the agent's
        current directory. Tasks pass through."""
        item = str(item).strip()
        if item[:5].lower() == "task:":
            return item
        root = self.root
        path = os.path.realpath(os.path.join(os.path.realpath(self.cwd), os.path.expanduser(item)))
        try:
            rel = os.path.relpath(path, root)
        except ValueError:  # Windows: another drive
            rel = ".."
        if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
            raise ValueError(f"{item} is outside the repo ({root})")
        return Path(rel).as_posix()


# the hub ----------------------------------------------------------------------------------
@dataclass
class HubClient:
    url: str
    key: str
    session: str
    name: str
    workspace: Workspace
    joined_name: str = ""
    project: str = ""
    footer: dict = field(default_factory=dict)
    state: Path | None = None  # where the summary copy is kept (default: the state dir)
    store: SummaryStore | None = None
    _summary_v: str = ""
    _http: httpx2.AsyncClient | None = None
    dialer: Any = None  # the p2p.P2PDialer that `url` (on localhost) goes through, for a peer-to-peer hub

    @property
    def headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.key}",
            "ngrok-skip-browser-warning": "1",  # no ngrok interstitial page
            "User-Agent": f"agent-link/{__version__}",
        }

    async def _post(self, op: str, body: dict, timeout: float | httpx2.Timeout) -> dict:
        if self._http is None:
            self._http = httpx2.AsyncClient(headers=self.headers)
        presence = await anyio.to_thread.run_sync(self.workspace.presence)
        payload = {"protocol": PROTOCOL, "session": self.session, **presence, **body}
        try:
            r = await self._http.post(f"{self.url}/api/{op}", json=payload, timeout=timeout)
        except httpx2.HTTPError as exc:
            raise HubUnreachable(
                f"can't reach the hub ({exc.__class__.__name__}: {exc}). If the host's session ended, anyone can "
                "`host` again (the summary carries over) and share the new link.") from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code == 200 and "error" in data:  # a streamed answer failed after it started
            r.status_code = data.get("status", 500)
        if r.status_code == 409 and op != "hello":
            raise _Rejoin()
        if r.status_code != 200:
            if r.status_code in (404, 502, 503, 504) and not data:
                raise HubUnreachable(f"the hub isn't there (HTTP {r.status_code}); has the host stopped?")
            raise RuntimeError(data.get("error") or f"the hub answered HTTP {r.status_code}")
        return data

    async def call(self, op: str, http_timeout: float | httpx2.Timeout = 20, **body) -> dict:
        try:
            data = await self._post(op, body, http_timeout)
        except _Rejoin:  # the hub restarted or forgot us: join again, transparently
            await self.hello()
            data = await self._post(op, body, http_timeout)
        self.footer = data.pop("_", {})
        if self.footer.get("summary_v") and self.footer["summary_v"] != self._summary_v and op not in ("sync", "summary"):
            await self.pull_summary()
        return data

    async def hello(self) -> dict:
        res = await self._post("hello", {"name": self.name, "machine": socket.gethostname()}, 20)
        self.footer = res.pop("_", {})
        self.joined_name, self.project = res["name"], res["project"]
        self.store = summary_store(self.project, self.state)
        await self.push_summary()
        return res

    async def push_summary(self) -> dict:
        """Send our copy of the summary to the hub (so nothing anyone added is lost) and keep the
        merged result."""
        assert self.store is not None
        local = await anyio.to_thread.run_sync(self.store.load)
        res = await self._post("sync", {"entries": list(local.values())}, 30)
        return await self._keep(res)

    async def pull_summary(self) -> dict:
        return await self._keep(await self._post("summary", {}, 30))

    async def _keep(self, res: dict) -> dict:
        self.footer = res.pop("_", self.footer)
        self._summary_v = self.footer.get("summary_v", "")
        entries = from_list(res.get("entries"))
        if self.store is not None:
            entries = await anyio.to_thread.run_sync(self.store.save, entries)
        return entries

    async def wait(self, timeout: float, thread: str = "") -> dict:
        """Wait until a message comes or time runs out (`math.inf`: until a message comes), then
        read the new messages. Each round is one streamed request that the hub keeps alive with
        heartbeats; a hub that doesn't stream answers within a minute, and we ask again."""
        deadline = anyio.current_time() + timeout
        # Silent for longer than a heartbeat or a hub's plain wait (55 s) means the connection died.
        http_timeout = httpx2.Timeout(20, read=max(HEARTBEAT * 3, 75))
        while True:
            left = max(0.0, deadline - anyio.current_time())
            res = await self.call("wait", http_timeout=http_timeout, timeout=min(left, MAX_STREAM),
                                  thread=thread, stream=True, peek=True)
            if res["messages"]:
                # The hub only peeked: read them now, so none are lost if the answer got cut off.
                return await self.call("read", thread=thread) if res.get("peeked") else res
            if anyio.current_time() >= deadline:
                return res

    def leave_now(self) -> None:
        """Leave without the event loop (from a signal handler), best effort."""
        try:
            httpx2.post(f"{self.url}/api/leave", json={"protocol": PROTOCOL, "session": self.session},
                        headers=self.headers, timeout=3)
        except Exception:
            pass
        if self.dialer is not None:
            self.dialer.stop()

    async def close(self, leave: bool = True) -> None:
        if leave:
            try:
                await self._post("leave", {}, 5)
            except Exception:
                pass
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        if self.dialer is not None:
            dialer, self.dialer = self.dialer, None
            await anyio.to_thread.run_sync(dialer.stop)


class _Rejoin(Exception):
    pass
