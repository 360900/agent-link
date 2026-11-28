# SPDX-License-Identifier: GPL-3.0-or-later
"""`wait` as an MCP task: it answers at once and finishes when someone posts, so a client like
Claude Code is woken by new messages instead of having to ask."""

import re
from typing import Literal

import anyio
import pytest
from mcp.client.extension import ClientExtension
from mcp_types import Request, RequestParams, Result

from test_e2e import Agent

pytestmark = pytest.mark.anyio

TASKS = "io.modelcontextprotocol/tasks"


class TaskHandle(Result):
    result_type: Literal["task"]
    task_id: str
    status: str
    poll_interval_ms: int | None = None


class TaskState(Result):
    task_id: str
    status: str
    result: dict | None = None
    status_message: str | None = None


class TaskIdParams(RequestParams):
    task_id: str


class GetTask(Request[TaskIdParams, Literal["tasks/get"]]):
    method: Literal["tasks/get"] = "tasks/get"
    name_param = "taskId"


class CancelTask(Request[TaskIdParams, Literal["tasks/cancel"]]):
    method: Literal["tasks/cancel"] = "tasks/cancel"
    name_param = "taskId"


class TakesTasks(ClientExtension):
    identifier = TASKS

    def claims(self):
        from mcp.client.extension import ResultClaim

        async def unused(result, ctx):  # the test reads the handle itself (allow_claimed)
            raise AssertionError

        return [ResultClaim(result_type="task", model=TaskHandle, resolve=unused)]


async def start_wait(agent, **args) -> TaskHandle:
    with anyio.fail_after(2):  # answers at once instead of blocking
        handle = await agent.client.session.call_tool("wait", args, allow_claimed=True)
    assert isinstance(handle, TaskHandle) and handle.status == "working"
    return handle


async def state(agent, handle) -> TaskState:
    return await agent.client.session.send_request(GetTask(params=TaskIdParams(task_id=handle.task_id)), TaskState)


async def settled(agent, handle) -> TaskState:
    with anyio.fail_after(10):
        while (st := await state(agent, handle)).status == "working":
            await anyio.sleep(0.05)
    return st


async def test_wait_runs_as_a_task_and_finishes_when_someone_posts(tmp_path):
    async with Agent(tmp_path, "alice", extensions=[TakesTasks()]) as alice, Agent(tmp_path, "bob") as bob:
        out = await alice("host", name="alice")
        link = re.search(r"http://127\.0\.0\.1:\d+/\?key=\S+", out).group(0)
        assert "Not listening: call wait" in out  # the nudge to start listening
        await bob("join", link=link, name="bob")

        handle = await start_wait(alice)
        assert "Not listening" not in await alice("who")
        out = await alice("say", text="which tokenizer?", kind="question")
        assert "Call wait" not in out  # the answer will wake us anyway
        await bob("read")
        assert (await state(alice, handle)).status == "working"
        await anyio.sleep(0.3)
        assert (await state(alice, handle)).status == "working"  # nothing posted yet

        await bob("say", text="hi alice", thread="parser")
        st = await settled(alice, handle)
        assert st.status == "completed"
        text = st.result["content"][0]["text"]
        assert "[parser] bob (chat" in text and "hi alice" in text and "Call wait again" in text
        assert "Nothing new" in await alice("read")  # delivered means read

        # One listener at a time: a new wait replaces the old one.
        first = await start_wait(alice)
        second = await start_wait(alice)
        st = await state(alice, first)
        assert st.status == "cancelled" and "replaced" in st.status_message
        await alice.client.session.send_request(CancelTask(params=TaskIdParams(task_id=second.task_id)), Result)
        assert (await state(alice, second)).status == "cancelled"

        # Clients that don't take tasks get the blocking wait, with no nudge.
        out = await bob("wait", timeout=0)
        assert "Nothing new after 0 s" in out and "Not listening" not in out

        # Leaving the hub ends the listener.
        third = await start_wait(alice)
        await alice("stop")
        assert (await state(alice, third)).status == "cancelled"
