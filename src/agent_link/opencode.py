# SPDX-License-Identifier: GPL-3.0-or-later
"""Delivering messages into an opencode session as they arrive.

opencode (v2) names the session behind each tool call in the call's `_meta`, and its local
service takes "synthetic" messages: input the model reads that the user didn't type, which
starts the agent if it's idle. Its registration file tells us where the service is and its
password, and is meant for local clients like this one."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx2

from .client import HubUnreachable

if TYPE_CHECKING:
    from .client import HubClient

SESSION_META = "ai.opencode/sessionID"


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


class Pusher:
    """Waits on the hub in the background and posts each batch of new messages into the
    opencode session, which starts its agent when idle (or reaches it before its next step)."""

    def __init__(self, client: Callable[[], HubClient | None], render: Callable[[dict], str]):
        self.client = client
        self.render = render
        self.session: str | None = None
        self.undelivered = 0  # messages taken from the hub that opencode wouldn't accept
        self._task: asyncio.Task | None = None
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

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._task = self._for = None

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
