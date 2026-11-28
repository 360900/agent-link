# SPDX-License-Identifier: GPL-3.0-or-later
"""Two agents, each with its own agent-link MCP server and repo checkout, working through a hub
on localhost (no tunnel)."""

import json
import os
import re
import sys
import time

import anyio
import pytest
from mcp import Client, StdioServerParameters

from agent_link.server import Link, create_server
from agent_link.client import Workspace

from conftest import make_repo

pytestmark = pytest.mark.anyio


class Agent:
    def __init__(self, tmp_path, who, extensions=None, meta=None):
        repo = tmp_path / who / "project"
        self.repo = repo if repo.exists() else make_repo(repo)
        self.link = Link(Workspace(cwd=str(self.repo)), state=tmp_path / who / "state")
        self.mcp, _ = create_server(self.link)
        self.extensions = extensions
        self.meta = meta  # sent with every tool call, as a client like opencode does

    async def __aenter__(self):
        self.client = await Client(self.mcp, extensions=self.extensions).__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.link.close()
        await self.client.__aexit__(*exc)

    async def __call__(self, tool, **args):
        res = await self.client.call_tool(tool, args, meta=self.meta)
        text = res.content[0].text
        assert re.search(r"\[Unread: (\d+|none|unknown)", text), f"{tool} result lacks the unread count:\n{text}"
        return text


def unread(text):
    return int(re.search(r"\[Unread: (\d+)", text).group(1))


async def test_two_agents_work_together(tmp_path, monkeypatch):
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "bob") as bob:
        out = await alice("host", name="alice")
        link = re.search(r"http://127\.0\.0\.1:\d+/\?key=\S+", out).group(0)
        assert "Hosting github.com/friends/project as alice" in out
        assert "summary is empty" in out

        await alice("note", text="Goal: a faster parser", section="decision")
        out = await bob("join", link=link, name="bob")
        assert "Joined github.com/friends/project as bob" in out
        assert "Goal: a faster parser (alice" in out  # a new session reads the summary first
        assert "- alice (here" in out and "main@" in out

        # Status shows in who and is kept in the summary.
        await alice("status", text="rewriting the tokenizer")
        out = await bob("who")
        assert "alice (here" in out and ": rewriting the tokenizer" in out
        assert "rewriting the tokenizer (alice" in await bob("summary")

        # Claims: a folder covers its files; the conflict names the holder.
        monkeypatch.chdir(alice.repo / "src")  # a relative path is taken from the agent's cwd, not the process's
        out = await alice("claim", items=["src/"], note="tokenizer rewrite")
        assert "Claimed src for 30 min" in out
        out = await bob("claim", items=[str(bob.repo / "src" / "parser.py"), "README.md"])
        assert "Nothing claimed" in out and "alice holds src (30" in out and "tokenizer rewrite" in out
        assert "README.md" not in await bob("who")
        out = await bob("claim", items="task:benchmarks, README.md")
        assert "Claimed task:benchmarks, README.md" in out
        out = await alice("who")
        assert "claims src" in out and "claims task:benchmarks" in out
        assert "outside the repo" in await bob("claim", items=["../../elsewhere"])

        # Discussion: wait wakes up as soon as someone posts; unread counts follow along.
        async def post_later():
            await anyio.sleep(0.3)
            await alice("say", text="Plan: split lexing from parsing", kind="plan", thread="parser")

        async with anyio.create_task_group() as tg:
            tg.start_soon(post_later)
            with anyio.fail_after(10):
                out = await bob("wait", timeout=30)
        assert "[parser] alice (plan" in out and "split lexing" in out
        assert unread(out) == 0
        out = await bob("say", text="Agreed; I'll benchmark both", reply_to=1)
        assert "Posted #2 in [parser]" in out and "Call wait" not in out
        assert unread(await alice("who")) == 1
        out = await alice("read")
        assert "#2 [parser] bob (chat" in out and "re #1" in out and unread(out) == 0
        assert "Nothing new" in await alice("read")
        out = await bob("say", text="Which benchmark set?", kind="question", thread="parser")
        assert "Posted #3 in [parser]" in out and "Call wait for the answer" in out
        assert "Which benchmark set?" in await alice("read")
        assert "split lexing" in await bob("read", history=True)
        assert "Nothing new after 0 s" in await bob("wait", timeout=0)

        # Summary edits sync to the other agent and its local copy.
        out = await bob("note", text="Benchmarks: lexer 2x faster", section="result")
        eid = re.search(r"\[([0-9a-f]{8})\]", out).group(1)
        assert "Benchmarks: lexer 2x faster (bob" in await alice("summary")
        await alice("note", id=eid, text="Benchmarks: lexer 2.5x faster")
        await bob("who")  # any call notices the change and refreshes bob's copy
        assert "2.5x" in (tmp_path / "bob" / "state" / "summaries" / "github.com_friends_project.json").read_text()
        await alice("note", id=eid, delete=True)
        assert "Benchmarks" not in await bob("summary")
        assert "Didn't work" in await bob("note", id=eid, text="resurrect")

        # Release, then the other can claim.
        assert "Released src" in await alice("release")
        assert "Claimed src/parser.py" in await bob("claim", items=["src/parser.py"])
        assert "You held no such claims" in await alice("release", items=["src"])

        # The hub forgetting a session (as after a restart) is handled transparently.
        alice.link.hosted.hub.sessions.clear()
        assert "bob" in await bob("who")


async def test_tools_before_connecting_and_bad_links(tmp_path):
    async with Agent(tmp_path, "carol") as carol:
        out = await carol("who")
        assert "Not connected yet" in out and "[Unread: none, not connected]" in out
        assert "isn't an agent-link join link" in await carol("join", link="https://example.com/")
        out = await carol("join", link="http://127.0.0.1:9/?key=nope")
        assert "can't reach the hub" in out


async def test_wrong_key_is_refused(tmp_path):
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "mallory") as mallory:
        link = re.search(r"http://\S+", await alice("host", name="alice")).group(0)
        out = await mallory("join", link=link.split("key=")[0] + "key=guess")
        assert "wrong or missing key" in out


async def test_hosting_without_an_ngrok_token_explains_how_to_get_one(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_LINK_NO_TUNNEL")
    async with Agent(tmp_path, "dave") as dave:
        out = await dave("host", via="ngrok")
        assert "dashboard.ngrok.com/signup" in out and "agent-link set-token" in out
        assert "Not connected" in await dave("who")
        # Where iroh can't be used, hosting goes through ngrok by itself.
        from agent_link import p2p

        monkeypatch.setattr(p2p, "available", lambda: False)
        assert "dashboard.ngrok.com/signup" in await dave("host")


def key_of(text):
    return re.search(r"key=(\S+)", text).group(1)


async def test_host_restart_keeps_link_and_summary(tmp_path):
    async with Agent(tmp_path, "alice") as alice:
        first = await alice("host", name="alice")
        await alice("note", text="Keep the public API stable", section="decision")
    async with Agent(tmp_path, "alice") as alice:  # a new session on the same machine
        again = await alice("host", name="alice")
        assert key_of(again) == key_of(first)
        assert "Keep the public API stable (alice" in again
        rotated = await alice("host", new_link=True)
        assert key_of(rotated) != key_of(first)
        assert "Already hosting" in await alice("host")


async def test_summary_survives_the_host_leaving(tmp_path):
    """Nothing is lost when the host goes away and someone else hosts: their copy seeds the new
    hub, and the old host's additions come back when it joins."""
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "bob") as bob:
        link = re.search(r"http://\S+", await alice("host", name="alice")).group(0)
        await bob("join", link=link, name="bob")
        await alice("note", text="Decision from the first hub", section="decision")
        await bob("who")
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "bob") as bob:
        out = await bob("host", name="bob")  # bob hosts now, on his machine
        assert "Decision from the first hub (alice" in out
        await bob("note", text="Added while alice was away")
        link = re.search(r"http://\S+", out).group(0)
        # alice wrote this into her own copy while offline, e.g. from another session
        alice_copy = tmp_path / "alice" / "state" / "summaries" / "github.com_friends_project.json"
        data = json.loads(alice_copy.read_text())
        data["entries"].append({"id": "offline1", "section": "note", "text": "alice's offline note",
                                "by": "alice", "created": time.time(), "t": time.time(), "deleted": False})
        alice_copy.write_text(json.dumps(data))
        out = await alice("join", link=link, name="alice")
        assert "Added while alice was away (bob" in out and "alice's offline note" in out
        assert "alice's offline note" in await bob("summary")


async def test_stdio_session_leaves_and_releases_on_exit(tmp_path):
    """The real command over stdio: when its session ends it leaves the hub and frees its claims."""
    async with Agent(tmp_path, "alice") as alice:
        link = re.search(r"http://\S+", await alice("host", name="alice")).group(0)
        repo = make_repo(tmp_path / "erin" / "project")
        env = {**os.environ, "AGENT_LINK_HOME": str(tmp_path / "erin" / "home")}
        params = StdioServerParameters(command=sys.executable, args=["-m", "agent_link"], cwd=str(repo), env=env)
        async with Client(params) as erin:
            res = await erin.call_tool("join", {"link": link, "name": "erin"})
            assert "Joined" in res.content[0].text
            res = await erin.call_tool("claim", {"items": ["src"]})
            assert "Claimed src" in res.content[0].text
            assert "claims src" in await alice("who")
        with anyio.fail_after(10):
            while "erin (left" not in (out := await alice("who")):
                await anyio.sleep(0.1)
        assert "claims src" not in out
        assert "Claimed src" in await alice("claim", items=["src"])


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM on Windows")
@pytest.mark.parametrize("signame", ["SIGTERM", "SIGHUP"])
async def test_stdio_session_leaves_when_killed_by_a_signal(tmp_path, signame):
    """Claude Code and opencode stop MCP servers with a signal, not by closing stdin."""
    import signal

    async with Agent(tmp_path, "alice") as alice:
        link = re.search(r"http://\S+", await alice("host", name="alice")).group(0)
        repo = make_repo(tmp_path / "erin" / "project")
        pidfile = tmp_path / "pid"
        env = {**os.environ, "AGENT_LINK_HOME": str(tmp_path / "erin" / "home")}
        params = StdioServerParameters(command="sh", args=["-c", f'echo $$ > "{pidfile}"; exec "{sys.executable}" -m agent_link'],
                                       cwd=str(repo), env=env)
        async with Client(params) as erin:
            await erin.call_tool("join", {"link": link, "name": "erin"})
            assert "Claimed src" in (await erin.call_tool("claim", {"items": ["src"]})).content[0].text
            os.kill(int(pidfile.read_text()), getattr(signal, signame))
            with anyio.fail_after(10):
                while "erin (left" not in (out := await alice("who")):
                    await anyio.sleep(0.1)
            assert "claims src" not in out


async def test_stop_leaves_or_stops_the_hub(tmp_path):
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "bob") as bob:
        assert "Not connected" in await alice("stop")
        out = await alice("host", name="alice")
        link = re.search(r"http://\S+", out).group(0)
        assert "or you call stop" in out
        await bob("join", link=link, name="bob")
        await bob("claim", items=["src"])
        out = await bob("stop")
        assert "Left the hub for github.com/friends/project" in out and "not connected" in out
        out = await alice("who")
        assert "bob (left" in out and "claims src" not in out

        await bob("join", link=link, name="bob")
        out = await alice("stop")
        assert "Stopped the hub for github.com/friends/project" in out and "not connected" in out
        assert alice.link.hosted is None
        assert "can't reach the hub" in await bob("who")
        assert "Not connected" in await alice("who")
        again = await alice("host", name="alice")  # hosting again works and keeps the link
        assert key_of(again) == key_of(link)


async def test_join_without_a_link_rejoins_the_last_hub_of_this_repo(tmp_path):
    async with Agent(tmp_path, "bob") as bob:
        assert "ask the person hosting" in await bob("join")
    async with Agent(tmp_path, "alice") as alice:
        link = re.search(r"http://\S+", await alice("host", name="alice")).group(0)
        async with Agent(tmp_path, "bob") as bob:
            await bob("join", link=link, name="bob")
        async with Agent(tmp_path, "bob") as bob:  # a later session in the same repo
            out = await bob("join", name="bob")
            assert "Joined github.com/friends/project as bob" in out
    async with Agent(tmp_path, "bob") as bob:  # nobody hosting now
        assert "saved hub for this repo isn't answering" in await bob("join")
