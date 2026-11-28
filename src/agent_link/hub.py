# SPDX-License-Identifier: GPL-3.0-or-later
"""The hub: the one place the agents meet.

A small JSON-over-HTTP API behind a secret key. Live state (who's here, messages, claims) is in
memory; the summary is saved to a file on the host after every change. Every reply carries the
caller's unread count, its claims that are about to run out and the summary's version, so each
tool call costs one round trip through the tunnel.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections import deque
from collections.abc import Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from .claims import ClaimTable
from .summary import Summary, from_list, to_list

PROTOCOL = 1
KINDS = ("plan", "question", "result", "chat")
MAX_MESSAGE = 8000
MAX_MESSAGES = 5000
MAX_BODY = 8_000_000
MAX_WAIT = 55  # seconds per plain (old clients') wait; proxies drop requests that stay silent longer
# A streamed wait sends a space every HEARTBEAT seconds (JSON allows leading whitespace), so the
# tunnel keeps it open: one request per hour instead of one a minute, which matters with
# ngrok's monthly request quota.
MAX_STREAM = 3600
HEARTBEAT = 15
AWAY_AFTER = 10 * 60
FORGET_AFTER = 24 * 3600


class HubError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _s(body: dict, key: str, limit: int, default: str = "") -> str:
    value = body.get(key, default)
    return ("" if value is None else str(value)).strip()[:limit]


class Hub:
    def __init__(self, key: str, project: str, summary: dict | None = None,
                 on_summary: Callable[[dict], None] | None = None):
        self.key = key
        self.project = project
        self.epoch = secrets.token_hex(4)  # tells clients this is a new hub (after a restart)
        self.sessions: dict[str, dict] = {}
        self.messages: deque[dict] = deque(maxlen=MAX_MESSAGES)
        self.next_id = 1
        self.claims = ClaimTable()
        self.summary = Summary(summary)
        self.on_summary = on_summary
        self._posted: asyncio.Event | None = None

    # sessions ---------------------------------------------------------------------------
    def _unique_name(self, session: str, wanted: str) -> str:
        taken = {s["name"].casefold() for sid, s in self.sessions.items() if sid != session and not s.get("left")}
        name, n = wanted, 2
        while name.casefold() in taken:
            name, n = f"{wanted}-{n}", n + 1
        return name

    def hello(self, session: str, body: dict) -> dict:
        wanted = _s(body, "name", 40) or "agent"
        s = self.sessions.get(session)
        if s is None:
            # A new session starts with nothing unread; `read` with history catches up.
            s = self.sessions[session] = {"seen": self.next_id - 1, "read_ids": set(), "status": "",
                                          "joined": time.time()}
        s.update(name=self._unique_name(session, wanted), left=False,
                 machine=_s(body, "machine", 80))
        self.claims.rename(session, s["name"])
        self._presence(s, body)
        return {"name": s["name"], "project": self.project, "messages": len(self.messages)}

    def _presence(self, s: dict, body: dict) -> None:
        s["last"] = time.time()
        for k in ("repo", "branch", "commit"):
            if k in body:
                s[k] = _s(body, k, 200)

    def leave(self, session: str) -> dict:
        s = self.sessions.get(session)
        released = self.claims.drop_session(session)
        if s:
            s["left"] = True
        return {"released": released}

    def _forget_old(self, now: float) -> None:
        for sid in [sid for sid, s in self.sessions.items() if now - s["last"] > FORGET_AFTER]:
            del self.sessions[sid]

    # messages ---------------------------------------------------------------------------
    def post(self, session: str, body: dict) -> dict:
        s = self.sessions[session]
        text = _s(body, "text", MAX_MESSAGE)
        if not text:
            raise HubError("the message is empty")
        kind = _s(body, "kind", 20, "chat").lower()
        if kind not in KINDS:
            raise HubError(f"kind must be one of {', '.join(KINDS)}")
        thread = _s(body, "thread", 80)
        try:
            reply_to = int(body.get("reply_to") or 0) or None
        except (TypeError, ValueError):
            raise HubError("reply_to must be a message number") from None
        if reply_to is not None:
            parent = next((m for m in self.messages if m["id"] == reply_to), None)
            if parent is None:
                raise HubError(f"no message #{reply_to}")
            thread = thread or parent["thread"]
        msg = {"id": self.next_id, "t": time.time(), "from": s["name"], "session": session,
               "thread": thread or "general", "kind": kind, "text": text, "reply_to": reply_to}
        self.next_id += 1
        self.messages.append(msg)
        if self._posted is not None:
            self._posted.set()
            self._posted = None
        return {"id": msg["id"], "thread": msg["thread"]}

    def _unread(self, session: str) -> list[dict]:
        s = self.sessions[session]
        done = s["read_ids"]
        return [m for m in self.messages if m["id"] > s["seen"] and m["session"] != session and m["id"] not in done]

    def _public(self, m: dict) -> dict:
        return {k: v for k, v in m.items() if k != "session"}

    def read(self, session: str, body: dict) -> dict:
        thread = _s(body, "thread", 80)
        limit = min(max(int(body.get("limit") or 50), 1), 200)
        s = self.sessions[session]
        if body.get("history"):
            # The whole thread (or everything), read or not: for catching up.
            msgs = [m for m in self.messages if not thread or m["thread"].casefold() == thread.casefold()]
            return {"messages": [self._public(m) for m in msgs[-limit:]], "more": max(0, len(msgs) - limit)}
        unread = self._unread(session)
        if thread:
            unread = [m for m in unread if m["thread"].casefold() == thread.casefold()]
        batch = unread[:limit]
        if batch and not thread:
            s["seen"] = batch[-1]["id"]
            s["read_ids"] = {i for i in s["read_ids"] if i > s["seen"]}
        else:
            # Reading one thread marks only that thread's messages as read.
            s["read_ids"].update(m["id"] for m in batch)
        return {"messages": [self._public(m) for m in batch], "more": len(unread) - len(batch)}

    def peek(self, session: str, body: dict) -> dict:
        """Like read, but leaves the messages unread: the client reads them once it has the
        answer, so none are lost when a connection drops on the way back."""
        thread = _s(body, "thread", 80).casefold()
        unread = [m for m in self._unread(session) if not thread or m["thread"].casefold() == thread]
        return {"messages": [self._public(m) for m in unread[:50]], "more": max(0, len(unread) - 50),
                "peeked": True}

    async def wait(self, session: str, body: dict) -> dict:
        raw = body.get("timeout")
        cap = MAX_STREAM if body.get("stream") else MAX_WAIT
        timeout = min(max(float(MAX_WAIT if raw is None else raw), 0), cap)
        deadline = time.monotonic() + timeout
        s = self.sessions[session]
        s["waiting"] = s.get("waiting", 0) + 1
        try:
            while True:
                res = self.peek(session, body) if body.get("peek") else self.read(session, body)
                left = deadline - time.monotonic()
                if res["messages"] or left <= 0:
                    return res
                if self._posted is None:
                    self._posted = asyncio.Event()
                try:
                    await asyncio.wait_for(self._posted.wait(), left)
                except TimeoutError:
                    pass
        finally:
            s["waiting"] -= 1
            s["last"] = time.time()

    # claims -----------------------------------------------------------------------------
    def claim(self, session: str, body: dict) -> dict:
        items = body.get("items")
        if not isinstance(items, list):
            raise HubError("items must be a list")
        try:
            return self.claims.claim(session, self.sessions[session]["name"], [str(i) for i in items],
                                     _s(body, "note", 300), float(body.get("minutes") or 30))
        except ValueError as exc:
            raise HubError(str(exc)) from None

    def release(self, session: str, body: dict) -> dict:
        items = body.get("items")
        try:
            return {"released": self.claims.release(session, None if not items else [str(i) for i in items])}
        except ValueError as exc:
            raise HubError(str(exc)) from None

    # status and overview ----------------------------------------------------------------
    def status(self, session: str, body: dict) -> dict:
        s = self.sessions[session]
        s["status"] = _s(body, "text", 300)
        # Also the lasting record of who works on what, one entry per person.
        eid = f"working-{s['name'].casefold()}"
        if s["status"]:
            self.summary.add(s["name"], "working", s["status"], eid=eid)
            self._summary_changed()
        elif eid in self.summary.entries and not self.summary.entries[eid]["deleted"]:
            self.summary.delete(eid, s["name"])
            self._summary_changed()
        return {"ok": True}

    def state(self) -> dict:
        now = time.time()
        self._forget_old(now)
        claims = self.claims.active(now)
        agents = []
        for sid, s in sorted(self.sessions.items(), key=lambda kv: -kv[1]["last"]):
            idle = 0 if s.get("waiting") else now - s["last"]  # waiting for messages counts as here
            agents.append({
                "name": s["name"], "machine": s.get("machine", ""), "repo": s.get("repo", ""),
                "branch": s.get("branch", ""), "commit": s.get("commit", ""), "status": s["status"],
                "presence": "left" if s.get("left") else ("away" if idle > AWAY_AFTER else "here"),
                "idle_s": round(idle),
                "claims": [{"item": c["item"], "note": c["note"],
                            "minutes_left": round((c["expires"] - now) / 60, 1)}
                           for c in claims if c["session"] == sid],
            })
        return {"project": self.project, "agents": agents}

    # summary ----------------------------------------------------------------------------
    def _summary_changed(self) -> None:
        if self.on_summary:
            self.on_summary(self.summary.entries)

    def note(self, session: str, body: dict) -> dict:
        by = self.sessions[session]["name"]
        eid = _s(body, "id", 40)
        try:
            if body.get("delete"):
                entry = self.summary.delete(eid, by)
            elif eid:
                text = body.get("text")
                entry = self.summary.edit(eid, by, None if text is None else str(text),
                                          _s(body, "section", 20) or None)
            else:
                entry = self.summary.add(by, _s(body, "section", 20, "note") or "note", _s(body, "text", 4000))
        except (KeyError, ValueError) as exc:
            raise HubError(str(exc.args[0])) from None
        self._summary_changed()
        return {"entry": entry}

    def sync(self, body: dict) -> dict:
        """Merge a client's copy into the hub's, and send back the result."""
        if self.summary.merge_in(from_list(body.get("entries"))):
            self._summary_changed()
        return {"entries": to_list(self.summary.entries)}

    # http -------------------------------------------------------------------------------
    def footer(self, session: str) -> dict:
        now = time.time()
        soon = [{"item": c["item"], "minutes_left": round((c["expires"] - now) / 60, 1)}
                for c in self.claims.active(now) if c["session"] == session and c["expires"] - now < 5 * 60]
        unread = len(self._unread(session)) if session in self.sessions else 0
        return {"unread": unread, "expiring": soon, "summary_v": f"{self.epoch}:{self.summary.version}"}

    def _caller(self, body: dict) -> str:
        session = _s(body, "session", 64)
        if not session:
            raise HubError("session missing")
        return session

    def _joined(self, session: str) -> dict:
        s = self.sessions.get(session)
        if s is None or s.get("left"):
            raise HubError("unknown session: join again", 409)
        return s

    async def handle(self, op: str, body: dict) -> dict:
        session = self._caller(body)
        if op == "hello":
            out = self.hello(session, body)
        else:
            s = self._joined(session)
            self._presence(s, body)
            handler = {
                "leave": lambda: self.leave(session),
                "post": lambda: self.post(session, body),
                "read": lambda: self.read(session, body),
                "claim": lambda: self.claim(session, body),
                "release": lambda: self.release(session, body),
                "status": lambda: self.status(session, body),
                "state": self.state,
                "note": lambda: self.note(session, body),
                "sync": lambda: self.sync(body),
                "summary": lambda: {"entries": to_list(self.summary.entries)},
            }.get(op)
            if op == "wait":
                out = await self.wait(session, body)
            elif handler is None:
                raise HubError(f"unknown call {op}", 404)
            else:
                out = handler()
        return {**out, "_": self.footer(session)}

    async def _streamed(self, body: dict):
        """A wait as a response that sends a space every HEARTBEAT seconds until the result."""
        job = asyncio.ensure_future(self.handle("wait", body))
        try:
            while not (await asyncio.wait({job}, timeout=HEARTBEAT))[0]:
                yield b" "
            try:
                out = job.result()
            except HubError as exc:
                out = {"error": str(exc), "status": exc.status}
            except (TypeError, ValueError) as exc:
                out = {"error": f"bad request: {exc}", "status": 400}
            yield json.dumps(out).encode()
        finally:
            job.cancel()

    def app(self) -> Starlette:
        async def api(request: Request) -> Response:
            given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not given or not secrets.compare_digest(given.encode(), self.key.encode()):
                return JSONResponse({"error": "wrong or missing key: check the link"}, status_code=401)
            raw = await request.body()
            if len(raw) > MAX_BODY:
                return JSONResponse({"error": "request too large"}, status_code=413)
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return JSONResponse({"error": "bad json"}, status_code=400)
            if body.get("protocol", PROTOCOL) != PROTOCOL:
                return JSONResponse({"error": f"this hub runs agent-link {__version__}; update agent-link"},
                                    status_code=400)
            op = request.path_params["op"]
            try:
                if op == "wait" and body.get("stream"):
                    self._joined(self._caller(body))  # so a stale session still gets its 409
                    return StreamingResponse(self._streamed(body), media_type="application/json")
                return JSONResponse(await self.handle(op, body))
            except HubError as exc:
                return JSONResponse({"error": str(exc)}, status_code=exc.status)
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": f"bad request: {exc}"}, status_code=400)

        async def index(_: Request) -> Response:
            return PlainTextResponse(
                "This is an agent-link hub. To join, install agent-link and tell your coding agent:\n"
                "  join <this link>\n")

        return Starlette(routes=[Route("/api/{op}", api, methods=["POST"]), Route("/", index)])
