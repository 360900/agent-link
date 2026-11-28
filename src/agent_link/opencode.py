# SPDX-License-Identifier: GPL-3.0-or-later
"""Delivering messages into an opencode session as they arrive, and leaving the hub when that
session is closed.

opencode (v2) names the session behind each tool call in the call's `_meta`, and its local
service takes "synthetic" messages: input the model reads that the user didn't type, which
starts the agent if it's idle. Its registration file tells us where the service is and its
password, and is meant for local clients like this one.

opencode runs MCP servers in its background service, so closing a session in the terminal
doesn't stop us. A small opencode plugin, which we install into opencode's global plugins
folder, tells us which sessions the terminals have open; once ours is closed we leave."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from importlib import resources

import anyio
import httpx2

from .client import HubUnreachable
from .paths import state_dir

if TYPE_CHECKING:
    from .client import HubClient

SESSION_META = "ai.opencode/sessionID"
FRESH = 20  # seconds a terminal's report of its open sessions counts (it writes one every 5)
WATCH_EVERY = 5  # seconds between looks at which sessions are open
CLOSED_AFTER = 15  # seconds after the last terminal closed before we leave
AWAY_AFTER = 60  # seconds our session may be out of every terminal's tabs (or view) before we leave


def session_of(meta: Any) -> str | None:
    sid = (meta or {}).get(SESSION_META) if isinstance(meta, dict) else None
    return sid if isinstance(sid, str) and sid.startswith("ses_") and len(sid) < 200 else None


def service() -> tuple[str, dict[str, str]] | None:
    """The opencode service that started us: its URL and auth headers, from its registration
    file. Each release channel has its own file; ours is the one whose process is our parent."""
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "opencode"
    found: list[tuple[str, dict]] = []
    for file in sorted(base.glob("service*.json")):
        try:
            info = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and isinstance(info.get("url"), str):
            found.append((file.name, info))
    info = next((i for _, i in found if i.get("pid") == os.getppid()), None)
    info = info or next((i for name, i in found if name == "service.json"), None)
    if info is None:
        return None
    headers = {}
    if isinstance(info.get("password"), str):
        token = base64.b64encode(f"opencode:{info['password']}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    return info["url"].rstrip("/"), headers


def plugin_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode" / "plugins" / "agent-link"


def viewers_dir() -> Path:
    return state_dir() / "opencode-viewers"


def install_plugin() -> bool:
    """Put agent-link's opencode plugin in opencode's global plugins folder, or bring it up to
    date; opencode loads it from there by itself. True when something was written."""
    files = {}
    for name in ("server.js", "tui.js"):
        files[name] = (resources.files(__package__) / "opencode_plugin" / name).read_text(encoding="utf-8")
    files["tui.js"] = files["tui.js"].replace('"__AGENT_LINK_VIEWERS__"', json.dumps(str(viewers_dir())))
    target, wrote = plugin_dir(), False
    for name, text in files.items():
        path = target / name
        try:
            if path.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        target.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        wrote = True
    return wrote


def open_sessions() -> set[str] | None:
    """The sessions open in any terminal with the plugin, or None when no terminal reports."""
    now, found, out = time.time(), False, set()
    for file in viewers_dir().glob("tui-*.json"):
        try:
            info = json.loads(file.read_text(encoding="utf-8"))
            fresh = now - info["t"] / 1000 < FRESH
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not fresh:
            with contextlib.suppress(OSError):
                if now - file.stat().st_mtime > 24 * 3600:
                    file.unlink()  # a terminal that crashed long ago
            continue
        found = True
        out.update(s for s in info.get("sessions") or [] if isinstance(s, str))
    return out if found else None


class Pusher:
    """Waits on the hub in the background and posts each batch of new messages into the
    opencode session, which starts its agent when idle (or reaches it before its next step)."""

    def __init__(self, client: Callable[[], HubClient | None], render: Callable[[dict], str],
                 closed: Callable[[], Awaitable[None]] | None = None):
        self.client = client
        self.render = render
        self.closed = closed  # called once the session is closed in every terminal: leave the hub
        self.session: str | None = None
        self.undelivered = 0  # messages taken from the hub that opencode wouldn't accept
        self._task: asyncio.Task | None = None
        self._watch: asyncio.Task | None = None
        self._for: HubClient | None = None

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def ensure(self) -> None:
        c = self.client()
        if self.active and self._for is c:
            return
        self.stop()
        if c is not None and self.session is not None and service() is not None:
            self._for = c
            self._task = asyncio.ensure_future(self._run(c))
            self._watch = asyncio.ensure_future(self._watch_session())

    def stop(self) -> None:
        for task in (self._task, self._watch):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self._task = self._watch = self._for = None

    async def _watch_session(self) -> None:
        """Leave once our session, seen open in a terminal before, has been closed everywhere.
        Clients without the plugin (the desktop app, a terminal on another computer) never
        report, so their sessions stay."""
        seen = gone = 0.0
        while True:
            await anyio.sleep(WATCH_EVERY)
            sid, now = self.session, time.monotonic()
            open_now = await anyio.to_thread.run_sync(open_sessions)
            if sid is not None and open_now is not None and sid in open_now:
                seen, gone = now, 0.0
            elif sid is not None and seen:
                gone = gone or now  # closed: its tab, or every terminal that had it
            else:
                gone = 0.0
            # A terminal that's still running may only have switched to another session.
            wait = CLOSED_AFTER if open_now is None else AWAY_AFTER
            if gone and now - gone >= wait:
                if self.closed is not None:
                    await self.closed()
                return

    async def _run(self, c: HubClient) -> None:
        trouble = 0.0
        while self.session is not None:
            try:
                res = await c.wait(math.inf)
                trouble = 0.0
            except HubUnreachable:
                trouble = trouble or time.monotonic()
                if time.monotonic() - trouble > 120:
                    return  # the hub is gone; the next tool call says so and joining again restarts this
                await anyio.sleep(5)
                continue
            if res["messages"] and not await self._deliver(res):
                self.undelivered += len(res["messages"])

    async def _deliver(self, res: dict) -> bool:
        n = len(res["messages"])
        names = sorted({m["from"] for m in res["messages"]})
        body = {"text": self.render(res), "delivery": "steer",
                "description": f"agent-link: {n} new message{'s' if n != 1 else ''} from {', '.join(names)}"}
        for attempt in range(3):
            if attempt:
                await anyio.sleep(2 * attempt)
            svc, sid = service(), self.session
            if svc is None or sid is None:
                return False
            url, headers = svc
            try:
                async with httpx2.AsyncClient(headers=headers, timeout=20) as http:
                    r = await http.post(f"{url}/api/session/{sid}/synthetic", json=body)
            except httpx2.HTTPError:
                continue
            if r.status_code < 300:
                return True
            if r.status_code == 404:  # the session is gone: wait for the next tool call to name one
                if self.session == sid:
                    self.session = None
                return False
        return False
