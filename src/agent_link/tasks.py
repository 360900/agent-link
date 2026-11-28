# SPDX-License-Identifier: GPL-3.0-or-later
"""MCP tasks (the io.modelcontextprotocol/tasks extension, protocol 2026-07-28): a tool call that
answers at once with a handle and finishes later. Claude Code polls the handle and, when the task
finishes while the session is idle, starts on the result by itself. That's how `wait` gets
messages to an agent the moment they're posted, without the agent asking again."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp_types import CLIENT_CAPABILITIES_META_KEY, RequestParams
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

TASKS = "io.modelcontextprotocol/tasks"
POLL_MS = 1000  # how often the client asks; the hub tells us at once, so this is the delay
KEEP_DONE = 3600  # seconds a finished task's result stays available

Runner = Callable[[dict[str, Any]], Awaitable[str]]


class TaskParams(RequestParams):
    task_id: str = Field(alias="taskId")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def accepts_tasks(ctx: Any) -> bool:
    """Whether this request's client takes a task as a tool result (it says so per request)."""
    if getattr(ctx, "protocol_version", None) not in MODERN_PROTOCOL_VERSIONS:
        return False
    caps = (getattr(ctx, "meta", None) or {}).get(CLIENT_CAPABILITIES_META_KEY)
    return isinstance(caps, dict) and isinstance(caps.get("extensions"), dict) and TASKS in caps["extensions"]


class Tasks(Extension):
    """Runs the tools in `runners` as tasks for clients that take them; other tools, and
    clients that don't, get the ordinary blocking call. `ready` says whether a task makes
    sense right now (when it doesn't, the tool answers normally, e.g. with "not connected")."""

    identifier = TASKS

    def __init__(self, runners: dict[str, Runner], ready: Callable[[], bool] = lambda: True,
                 observe: Callable[[Any], None] = lambda ctx: None):
        self.runners = runners
        self.ready = ready
        self.observe = observe  # sees every tool call's context first
        self.jobs: dict[str, dict[str, Any]] = {}
        self.supported = False  # the latest tool call came from a client that takes tasks

    # bookkeeping ----------------------------------------------------------------------------
    def open(self, tool: str) -> bool:
        return any(j["tool"] == tool and j["status"] == "working" for j in self.jobs.values())

    def cancel_all(self, why: str = "") -> None:
        for job in list(self.jobs.values()):
            self._cancel(job, why)

    def _cancel(self, job: dict[str, Any], why: str) -> None:
        if job["status"] == "working":
            self._finish(job, "cancelled", statusMessage=why or None)
            job["runner"].cancel()

    def _finish(self, job: dict[str, Any], status: str, **fields: Any) -> None:
        job.update(status=status, lastUpdatedAt=_now(), done=time.monotonic(),
                   **{k: v for k, v in fields.items() if v is not None})

    def _prune(self) -> None:
        now = time.monotonic()
        for tid in [tid for tid, j in self.jobs.items() if j.get("done") and now - j["done"] > KEEP_DONE]:
            del self.jobs[tid]

    @staticmethod
    def _wire(job: dict[str, Any]) -> dict[str, Any]:
        out = {k: job[k] for k in ("taskId", "status", "createdAt", "lastUpdatedAt")}
        out["ttlMs"] = None if job["status"] == "working" else KEEP_DONE * 1000
        out["pollIntervalMs"] = POLL_MS
        for k in ("statusMessage", "result", "error"):
            if k in job:
                out[k] = job[k]
        return out

    # starting -------------------------------------------------------------------------------
    def start(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Start `tool` as a task. One task per tool runs at a time: a new one replaces the old."""
        self._prune()
        for job in list(self.jobs.values()):
            if job["tool"] == tool:
                self._cancel(job, f"replaced by a newer {tool}")
        now = _now()
        job: dict[str, Any] = {"taskId": f"{tool}-{secrets.token_hex(8)}", "tool": tool, "status": "working",
                               "createdAt": now, "lastUpdatedAt": now}
        job["runner"] = asyncio.ensure_future(self._run(job, arguments))
        self.jobs[job["taskId"]] = job
        return {"resultType": "task", **self._wire(job)}

    async def _run(self, job: dict[str, Any], arguments: dict[str, Any]) -> None:
        try:
            text = await self.runners[job["tool"]](arguments)
        except asyncio.CancelledError:
            if job["status"] == "working":
                self._finish(job, "cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 (reported to the client as the task's error)
            if job["status"] == "working":
                self._finish(job, "failed", error={"code": INTERNAL_ERROR, "message": str(exc) or repr(exc)})
            return
        if job["status"] == "working":
            self._finish(job, "completed", result={"content": [{"type": "text", "text": text}], "isError": False})

    # protocol -------------------------------------------------------------------------------
    async def intercept_tool_call(self, params, ctx, call_next):
        self.supported = accepts_tasks(ctx)
        self.observe(ctx)
        if params.name in self.runners and self.supported and self.ready():
            return self.start(params.name, params.arguments or {})
        return await call_next(ctx)

    def _job(self, task_id: str) -> dict[str, Any]:
        job = self.jobs.get(task_id)
        if job is None:
            raise MCPError(code=INVALID_PARAMS, message=f"no task {task_id}")
        return job

    async def _get(self, ctx: Any, params: TaskParams) -> dict[str, Any]:
        return {"resultType": "complete", **self._wire(self._job(params.task_id))}

    async def _cancel_request(self, ctx: Any, params: TaskParams) -> dict[str, Any]:
        self._cancel(self._job(params.task_id), "cancelled by the client")
        return {"resultType": "complete"}

    def methods(self) -> Sequence[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return (MethodBinding("tasks/get", TaskParams, self._get, versions),
                MethodBinding("tasks/cancel", TaskParams, self._cancel_request, versions))
