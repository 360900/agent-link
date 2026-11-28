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
    state = tmp_path / "xdg_state_home"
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


async def test_plugin_is_installed_and_closing_the_session_leaves_the_hub(tmp_path, opencode, monkeypatch):
    from agent_link import opencode as oc

    monkeypatch.setattr(oc, "WATCH_EVERY", 0.05)
    monkeypatch.setattr(oc, "CLOSED_AFTER", 0.3)
    monkeypatch.setattr(oc, "AWAY_AFTER", 0.6)
    meta = {"ai.opencode/sessionID": SESSION}
    async with Agent(tmp_path, "alice", meta=meta) as alice, Agent(tmp_path, "bob") as bob:
        out = await alice("host", name="alice")
        link = re.search(r"http://127\.0\.0\.1:\d+/\?key=\S+", out).group(0)
        assert "Installed agent-link's opencode plugin" in out
        tui = (oc.plugin_dir() / "tui.js").read_text()
        assert json.dumps(str(oc.viewers_dir())) in tui and "__AGENT_LINK_VIEWERS__" not in tui
        assert (oc.plugin_dir() / "server.js").exists()
        assert "Installed" not in await alice("who")  # said once
        await bob("join", link=link, name="bob")

        def report(*sessions, pid=1):
            oc.viewers_dir().mkdir(parents=True, exist_ok=True)
            (oc.viewers_dir() / f"tui-{pid}.json").write_text(
                json.dumps({"t": time.time() * 1000, "sessions": list(sessions)}))

        async def gone(timeout):
            with anyio.fail_after(timeout):
                while alice.link.client is not None:
                    await anyio.sleep(0.05)

        # Open in a terminal, then another session is shown: it stays a while, then leaves.
        report(SESSION)
        await anyio.sleep(0.3)
        report("ses_other")
        await anyio.sleep(0.4)
        assert alice.link.client is not None  # only switched away so far
        # A terminal that only switched away keeps the session for AWAY_AFTER; then it's gone.
        await gone(3)
        assert "Not connected" in await alice("who")


async def test_closing_the_last_terminal_leaves_the_hub_soon(tmp_path, opencode, monkeypatch):
    from agent_link import opencode as oc

    monkeypatch.setattr(oc, "WATCH_EVERY", 0.05)
    monkeypatch.setattr(oc, "CLOSED_AFTER", 0.3)
    monkeypatch.setattr(oc, "AWAY_AFTER", 60)
    async with Agent(tmp_path, "alice") as alice, \
            Agent(tmp_path, "bob", meta={"ai.opencode/sessionID": SESSION}) as bob:
        out = await alice("host", name="alice")
        await bob("join", link=re.search(r"http://127\.0\.0\.1:\d+/\?key=\S+", out).group(0), name="bob")
        await bob("claim", items=["README.md"])
        oc.viewers_dir().mkdir(parents=True, exist_ok=True)
        file = oc.viewers_dir() / "tui-7.json"
        file.write_text(json.dumps({"t": time.time() * 1000, "sessions": [SESSION]}))
        await anyio.sleep(0.3)
        file.unlink()  # the terminal exits
        with anyio.fail_after(3):
            while bob.link.client is not None:
                await anyio.sleep(0.05)
        out = await alice("who")
        assert "bob (left" in out and "README.md" not in out  # gone, and its claims released


async def test_sessions_no_terminal_reports_on_stay(tmp_path, opencode, monkeypatch):
    """The desktop app or a terminal on another computer has no plugin: never seen, never left."""
    from agent_link import opencode as oc

    monkeypatch.setattr(oc, "WATCH_EVERY", 0.05)
    monkeypatch.setattr(oc, "CLOSED_AFTER", 0.1)
    async with Agent(tmp_path, "alice", meta={"ai.opencode/sessionID": SESSION}) as alice:
        await alice("host", name="alice")
        await anyio.sleep(0.5)
        assert alice.link.client is not None
