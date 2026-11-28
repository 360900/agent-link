# SPDX-License-Identifier: GPL-3.0-or-later
import anyio
import httpx2
import pytest

from agent_link import client as client_mod
from agent_link import hub as hub_mod
from agent_link.client import HubClient, Workspace
from agent_link.host import HostedHub, parse_link
from agent_link.hub import Hub

pytestmark = pytest.mark.anyio


def http(hub):
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=hub.app()), base_url="http://hub")


async def test_key_and_protocol_are_checked():
    hub = Hub("secret", "p")
    async with http(hub) as h:
        assert (await h.post("/api/hello", json={"session": "s"})).status_code == 401
        bad = await h.post("/api/hello", json={"session": "s"}, headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 401
        auth = {"Authorization": "Bearer secret"}
        r = await h.post("/api/hello", json={"session": "s", "protocol": 99}, headers=auth)
        assert r.status_code == 400 and "update agent-link" in r.json()["error"]
        r = await h.post("/api/state", json={"session": "unknown"}, headers=auth)
        assert r.status_code == 409
        assert (await h.post("/api/hello", content=b"[1]", headers=auth)).status_code == 400
        assert (await h.post("/api/nope", json={"session": "s"}, headers=auth)).status_code == 409
        await h.post("/api/hello", json={"session": "s"}, headers=auth)
        assert (await h.post("/api/nope", json={"session": "s"}, headers=auth)).status_code == 404
        page = await h.get("/")
        assert page.status_code == 200 and "agent-link hub" in page.text and "secret" not in page.text


async def test_names_are_unique_and_kinds_checked():
    hub = Hub("k", "p")
    assert (await hub.handle("hello", {"session": "1", "name": "sam"}))["name"] == "sam"
    assert (await hub.handle("hello", {"session": "2", "name": "Sam"}))["name"] == "Sam-2"
    assert (await hub.handle("hello", {"session": "1", "name": "sam"}))["name"] == "sam"  # rejoining keeps it
    with pytest.raises(hub_mod.HubError, match="kind must be"):
        await hub.handle("post", {"session": "1", "text": "x", "kind": "shout"})
    with pytest.raises(hub_mod.HubError, match="no message #5"):
        await hub.handle("post", {"session": "1", "text": "x", "reply_to": 5})


async def test_reading_one_thread_leaves_the_others_unread():
    hub = Hub("k", "p")
    for s in ("a", "b"):
        await hub.handle("hello", {"session": s, "name": s})
    await hub.handle("post", {"session": "a", "text": "1", "thread": "x"})
    await hub.handle("post", {"session": "a", "text": "2", "thread": "y"})
    await hub.handle("post", {"session": "a", "text": "3", "thread": "x"})
    res = await hub.handle("read", {"session": "b", "thread": "X"})
    assert [m["text"] for m in res["messages"]] == ["1", "3"] and res["_"]["unread"] == 1
    res = await hub.handle("read", {"session": "b"})
    assert [m["text"] for m in res["messages"]] == ["2"] and res["_"]["unread"] == 0
    assert (await hub.handle("state", {"session": "a"}))["_"]["unread"] == 0  # own messages don't count


async def test_long_waits_span_several_requests(monkeypatch, tmp_path):
    """Each round is one streamed request kept alive with heartbeats, and messages are only
    marked read once the client has them."""
    monkeypatch.setattr(hub_mod, "MAX_STREAM", 0.3)
    monkeypatch.setattr(client_mod, "MAX_STREAM", 0.3)
    monkeypatch.setattr(hub_mod, "HEARTBEAT", 0.05)
    hosted = HostedHub("p", tunnel=False, state=tmp_path)
    url, key = parse_link(await anyio.to_thread.run_sync(hosted.start))
    a = HubClient(url, key, "sa", "a", Workspace(str(tmp_path)), state=tmp_path / "a")
    b = HubClient(url, key, "sb", "b", Workspace(str(tmp_path)), state=tmp_path / "b")
    try:
        await a.hello()
        await b.hello()

        async def later():
            await anyio.sleep(1)
            await a.call("post", text="done")

        async with anyio.create_task_group() as tg:
            tg.start_soon(later)
            with anyio.fail_after(5):
                res = await b.wait(3)
        assert [m["text"] for m in res["messages"]] == ["done"]
        with anyio.fail_after(5):
            assert (await b.wait(0.8))["messages"] == []
    finally:
        await a.close()
        await b.close()
        hosted.stop()


def test_parse_link():
    assert parse_link(" <https://x.ngrok-free.app/?key=abc> ") == ("https://x.ngrok-free.app", "abc")
    for bad in ("x.ngrok-free.app/?key=abc", "https://x.ngrok-free.app/", "ftp://x/?key=a"):
        with pytest.raises(ValueError):
            parse_link(bad)


def test_workspace_paths(tmp_path):
    from conftest import make_repo

    repo = make_repo(tmp_path / "r")
    ws = Workspace(str(repo / "src"))
    assert ws.relative("parser.py") == "src/parser.py"
    assert ws.relative(str(repo)) == "."
    assert ws.relative("../docs/new.md") == "docs/new.md"  # files that don't exist yet are fine
    assert ws.relative("task:Docs") == "task:Docs"
    with pytest.raises(ValueError):
        ws.relative("../../outside")
    assert ws.presence()["repo"] == "github.com/friends/project"
    assert ws.presence()["branch"] == "main"


@pytest.mark.parametrize("origin", ["git@github.com:Friends/Project.git", "https://github.com/friends/project",
                                    "ssh://git@github.com/friends/project.git", "https://user:tok@github.com/friends/project.git/"])
def test_repo_identity_matches_across_clone_urls(tmp_path, origin):
    from conftest import make_repo

    from agent_link.client import repo_identity

    assert repo_identity(str(make_repo(tmp_path / "r", origin))) == "github.com/friends/project"


async def test_status_is_kept_in_the_summary_and_cleared_with_it():
    saved = []
    hub = Hub("k", "p", on_summary=lambda entries: saved.append(dict(entries)))
    await hub.handle("hello", {"session": "1", "name": "Ann"})
    await hub.handle("status", {"session": "1", "text": "fixing CI"})
    e = hub.summary.entries["working-ann"]
    assert (e["section"], e["text"], e["by"], e["deleted"]) == ("working", "fixing CI", "Ann", False)
    await hub.handle("status", {"session": "1", "text": ""})
    assert hub.summary.entries["working-ann"]["deleted"]
    assert len(saved) == 2  # the host saved the summary after each change
    await hub.handle("status", {"session": "1", "text": ""})
    assert len(saved) == 2


async def test_tunnel_is_opened_and_closed_outside_the_event_loop(monkeypatch, tmp_path):
    """The ngrok SDK only schedules the work when called inside a running loop; make sure the
    tunnel really opens and closes even when start and stop are called from async code."""
    import asyncio
    import sys
    import types

    calls = []

    def in_loop():
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    class Listener:
        def url(self):
            return "https://fake.ngrok-free.app"

    fake = types.SimpleNamespace(
        forward=lambda port, authtoken: calls.append(("forward", in_loop())) or Listener(),
        disconnect=lambda url: calls.append(("disconnect", in_loop())),
    )
    monkeypatch.setitem(sys.modules, "ngrok", fake)
    hosted = HostedHub("p", tunnel=True, authtoken="2" + "a" * 30, state=tmp_path)
    assert hosted.start().startswith("https://fake.ngrok-free.app/?key=")
    hosted.stop()
    assert calls == [("forward", False), ("disconnect", False)]


async def test_stopping_doesnt_wait_out_a_long_poll(tmp_path):
    import time

    hosted = HostedHub("p", tunnel=False, state=tmp_path)
    url, key = parse_link(await anyio.to_thread.run_sync(hosted.start))
    c = HubClient(url, key, "s", "c", Workspace(str(tmp_path)), state=tmp_path / "c")
    await c.hello()
    async with anyio.create_task_group() as tg:
        async def waiting():
            try:
                await c.wait(50)
            except Exception:
                pass

        tg.start_soon(waiting)
        await anyio.sleep(0.3)
        t = time.monotonic()
        await anyio.to_thread.run_sync(hosted.stop)
        assert time.monotonic() - t < 5
        tg.cancel_scope.cancel()
    await c.close(leave=False)


async def test_streamed_wait_sends_heartbeats_and_leaves_messages_unread(monkeypatch):
    monkeypatch.setattr(hub_mod, "HEARTBEAT", 0.05)
    hub = Hub("k", "p")
    auth = {"Authorization": "Bearer k"}
    for s in ("a", "b"):
        await hub.handle("hello", {"session": s, "name": s})
    async with http(hub) as h:
        r = await h.post("/api/wait", json={"session": "zz", "stream": True}, headers=auth)
        assert r.status_code == 409  # a stale session is told to join again before the stream starts

        presence = lambda: [a["presence"] for a in hub.state()["agents"] if a["name"] == "b"]  # noqa: E731
        monkeypatch.setattr(hub_mod, "AWAY_AFTER", 0.2)
        await anyio.sleep(0.25)
        assert presence() == ["away"]

        async def later():
            await anyio.sleep(0.3)
            assert presence() == ["here"]  # waiting for messages counts as being here
            await hub.handle("post", {"session": "a", "text": "hi"})

        async with anyio.create_task_group() as tg:
            tg.start_soon(later)
            r = await h.post("/api/wait", json={"session": "b", "stream": True, "peek": True, "timeout": 5},
                             headers=auth)
        assert r.status_code == 200 and r.content.startswith(b" ")  # heartbeats, then the answer
        res = r.json()
        assert res["peeked"] and [m["text"] for m in res["messages"]] == ["hi"]
        assert res["_"]["unread"] == 1  # peeking doesn't mark it read
        assert [m["text"] for m in (await hub.handle("read", {"session": "b"}))["messages"]] == ["hi"]
