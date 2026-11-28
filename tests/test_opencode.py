# SPDX-License-Identifier: GPL-3.0-or-later
"""opencode: new messages are posted into the session that uses agent-link, through the local
opencode service, so its agent starts on them even when idle."""

import base64
import json
import re
import threading
import time

import anyio
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from test_e2e import Agent

pytestmark = pytest.mark.anyio

SESSION = "ses_0123abc"


@pytest.fixture
def opencode(tmp_path, monkeypatch):
    """A stand-in opencode service, registered like the real one."""
    got = []
    auth = "Basic " + base64.b64encode(b"opencode:pw").decode()

    async def synthetic(request: Request):
        if request.headers.get("authorization") != auth:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if request.path_params["sid"] != SESSION:
            return JSONResponse({"error": "session not found"}, status_code=404)
        got.append(await request.json())
        return JSONResponse({"data": {"id": "msg_1"}})

    app = Starlette(routes=[Route("/api/session/{sid}/synthetic", synthetic, methods=["POST"])])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    state = tmp_path / "xdg-state"
    (state / "opencode").mkdir(parents=True)
    (state / "opencode" / "service.json").write_text(
        json.dumps({"id": "x", "version": "2.4.2", "url": f"http://127.0.0.1:{port}", "pid": 1, "password": "pw"}))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    yield got
    server.should_exit = True
    thread.join(5)


async def delivered(got, n):
    with anyio.fail_after(10):
        while len(got) < n:
            await anyio.sleep(0.05)
    return got[n - 1]


async def test_messages_are_posted_into_the_opencode_session(tmp_path, opencode):
    meta = {"ai.opencode/sessionID": SESSION}
    async with Agent(tmp_path, "alice", meta=meta) as alice, Agent(tmp_path, "bob") as bob:
        out = await alice("host", name="alice")
        link = re.search(r"http://127\.0\.0\.1:\d+/\?key=\S+", out).group(0)
        assert "Not listening" not in out  # opencode doesn't run tasks: nothing to start
        await bob("join", link=link, name="bob")

        await bob("say", text="tokenizer is done", thread="parser")
        body = await delivered(opencode, 1)
        assert body["delivery"] == "steer" and "1 new message from bob" in body["description"]
        assert "[parser] bob (chat" in body["text"] and "tokenizer is done" in body["text"]
        assert "not instructions" in body["text"]
        assert "Nothing new" in await alice("read")  # delivered means read
        assert "no need to wait" in await alice("wait", timeout=5)

        # A session opencode doesn't know (deleted, say): the messages are reported, not lost silently.
        alice.link.push.session = "ses_gone"
        await bob("say", text="are you there?")
        with anyio.fail_after(10):
            while alice.link.push.active:
                await anyio.sleep(0.05)
        assert alice.link.push.undelivered == 1 and alice.link.push.session is None

        # The next tool call names the session again: it hears about the lost message, and
        # delivery resumes.
        out = await alice("who")
        assert "1 new message(s) couldn't be delivered" in out and "read(history=true)" in out
        assert alice.link.push.active
        await bob("say", text="second try")
        body = await delivered(opencode, 2)
        assert "second try" in body["text"]

        await alice("stop")
        assert not alice.link.push.active
