# SPDX-License-Identifier: GPL-3.0-or-later
"""Hosting and joining peer to peer over iroh. Offline: relays and discovery are off, and the
host's local addresses go in the link (AGENT_LINK_IROH_LOCAL)."""

import re

import anyio
import pytest

from agent_link import p2p
from agent_link.host import make_link, parse_link

from test_e2e import Agent

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(not p2p.available(), reason="no iroh build for this platform")]


@pytest.fixture
def iroh_local(monkeypatch):
    monkeypatch.delenv("AGENT_LINK_NO_TUNNEL")
    monkeypatch.setenv("AGENT_LINK_IROH_LOCAL", "1")
    monkeypatch.setattr(p2p, "CONNECT_TIMEOUT", 3)  # unreachable hosts are given up on quickly


def test_links():
    eid = "a" * 64
    assert parse_link(f"agent-link://{eid}/?key=k1") == (f"agent-link://{eid}", "k1")
    url, key = parse_link(make_link(p2p.make_url(eid, ["127.0.0.1:5", "[::1]:6"]), "k2"))
    assert key == "k2" and p2p.parse_url(url) == (eid, ["127.0.0.1:5", "[::1]:6"])
    with pytest.raises(ValueError):
        parse_link(f"agent-link://{eid}/")  # no key


async def test_host_and_join_over_iroh(tmp_path, iroh_local):
    async with Agent(tmp_path, "alice") as alice, Agent(tmp_path, "bob") as bob:
        out = await alice("host", name="alice")
        link = re.search(r"agent-link://\S+", out).group(0)
        eid = p2p.parse_url(parse_link(link)[0])[0]
        out = await bob("join", link=link, name="bob")
        assert "Joined github.com/friends/project as bob" in out and "- alice (here" in out

        # Everything goes through the tunnel, including streamed waits.
        async def later():
            await anyio.sleep(0.5)
            await alice("say", text="over iroh", thread="p2p")

        async with anyio.create_task_group() as tg:
            tg.start_soon(later)
            with anyio.fail_after(15):
                out = await bob("wait", timeout=10)
        assert "[p2p] alice (chat" in out and "over iroh" in out
        assert "Claimed README.md" in await bob("claim", items=["README.md"])

        # The host restarts with the same endpoint id, so the link stays. (Offline, its port
        # changes too, so bob joins with the new link; online, discovery finds it by the id.)
        await alice("stop")
        with anyio.fail_after(p2p.CONNECT_TIMEOUT + 15):
            assert "reach" in await bob("who")
        out = await alice("host", name="alice")
        link = re.search(r"agent-link://\S+", out).group(0)
        assert p2p.parse_url(parse_link(link)[0])[0] == eid
        assert "Joined" in await bob("join", link=link, name="bob")
        assert "bob (here" in await alice("who")

        await bob("stop")
        assert "bob (left" in await alice("who")


async def test_joining_an_unreachable_host_says_so(tmp_path, iroh_local):
    async with Agent(tmp_path, "bob") as bob:
        dead = make_link(p2p.make_url("b" * 64, ["127.0.0.1:9"]), "k")
        # Not a valid endpoint id, or nobody there: either way a plain answer, not a hang.
        with anyio.fail_after(p2p.CONNECT_TIMEOUT + 15):
            out = await bob("join", link=dead)
        assert "Not connected" in await bob("who")
        assert "join link" in out or "reach" in out
