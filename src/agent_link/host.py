# SPDX-License-Identifier: GPL-3.0-or-later
"""Hosting: running a hub on this machine and publishing it through an ngrok tunnel."""

from __future__ import annotations

import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .hub import Hub
from .paths import config_dir, slug, state_dir, write_private
from .summary import SummaryStore

NO_TOKEN = """\
Hosting needs an ngrok authtoken (only the host needs one; joining doesn't). Once:
1. Sign up for a free ngrok account: https://dashboard.ngrok.com/signup
2. Copy your authtoken: https://dashboard.ngrok.com/get-started/your-authtoken
3. Either run `agent-link set-token` in a terminal and paste it there (it stays out of this chat),
   or call `host` again with authtoken=<token>. It's saved either way, so this is needed once.
   Setting NGROK_AUTHTOKEN in the environment works too."""


def token_file() -> Path:
    return config_dir() / "ngrok-authtoken"


def _ngrok_config_files() -> list[Path]:
    home = Path.home()
    files = [Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "ngrok" / "ngrok.yml",
             home / "Library" / "Application Support" / "ngrok" / "ngrok.yml",
             home / ".ngrok2" / "ngrok.yml"]
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        files.append(Path(os.environ["LOCALAPPDATA"]) / "ngrok" / "ngrok.yml")
    return files


def ngrok_token() -> str | None:
    """NGROK_AUTHTOKEN, the token agent-link saved, or the one the ngrok agent is set up with."""
    if tok := os.environ.get("NGROK_AUTHTOKEN", "").strip():
        return tok
    try:
        if tok := token_file().read_text(encoding="utf-8").strip():
            return tok
    except OSError:
        pass
    if os.environ.get("AGENT_LINK_HOME"):  # isolated (tests): don't look at the real ngrok config
        return None
    for cfg in _ngrok_config_files():
        try:
            m = re.search(r"^\s*authtoken:\s*['\"]?([\w-]+)", cfg.read_text(encoding="utf-8"), re.M)
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def save_ngrok_token(token: str) -> None:
    token = token.strip()
    if not re.fullmatch(r"[\w-]{20,}", token):
        raise ValueError("that doesn't look like an ngrok authtoken")
    write_private(token_file(), token + "\n")


def link_key(project: str, rotate: bool = False, state: Path | None = None) -> str:
    """The secret in this project's join link. It's kept, so a restarted hub keeps its link
    (ngrok gives free accounts a fixed domain); rotating it locks out everyone with the old link."""
    path = (state or state_dir()) / "keys" / f"{slug(project)}.key"
    if not rotate:
        try:
            if key := path.read_text(encoding="utf-8").strip():
                return key
        except OSError:
            pass
    key = secrets.token_urlsafe(24)
    write_private(path, key + "\n")
    return key


def _joined_file(repo: str, state: Path | None) -> Path:
    return (state or state_dir()) / "joined" / f"{slug(repo)}.link"


def remember_link(repo: str, link: str, state: Path | None = None) -> None:
    """Keep the last link joined from this repo, so the next session can join without asking."""
    write_private(_joined_file(repo, state), link.strip() + "\n")


def remembered_link(repo: str, state: Path | None = None) -> str | None:
    try:
        return _joined_file(repo, state).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def make_link(url: str, key: str) -> str:
    return f"{url.rstrip('/')}/?key={key}"


def parse_link(link: str) -> tuple[str, str]:
    """A join link -> (hub URL, key)."""
    link = link.strip().strip("<>\"'")
    u = urlparse(link)
    key = (parse_qs(u.query).get("key") or [""])[0]
    if u.scheme not in ("http", "https") or not u.netloc or not key:
        raise ValueError("that isn't an agent-link join link (it looks like https://....ngrok-free.dev/?key=...)")
    return f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}", key


def _outside_loop(fn, *args, **kwargs):
    """Call an ngrok SDK function in a thread without an event loop. Inside a running loop the
    SDK returns a task instead of doing the work, which nobody would await."""
    out: dict = {}

    def run() -> None:
        try:
            out["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 (re-raised in the caller's thread)
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True, name="agent-link-ngrok")
    t.start()
    t.join(60)
    if "error" in out:
        raise out["error"]
    if t.is_alive():
        raise RuntimeError("ngrok didn't answer within 60 s")
    return out.get("value")


def summary_store(project: str, state: Path | None = None) -> SummaryStore:
    return SummaryStore((state or state_dir()) / "summaries" / f"{slug(project)}.json", project)


class HostedHub:
    """A hub served on 127.0.0.1 in a background thread and, with tunnel=True, published
    through ngrok."""

    def __init__(self, project: str, tunnel: bool = True, authtoken: str | None = None, rotate_key: bool = False,
                 state: Path | None = None):
        self.project = project
        self.tunnel = tunnel
        self.authtoken = authtoken
        self.store = summary_store(project, state)
        self.hub = Hub(link_key(project, rotate_key, state), project, self.store.load(), on_summary=self.store.save)
        self.local_url = ""
        self.public_url: str | None = None
        self._server = None
        self._thread: threading.Thread | None = None

    @property
    def link(self) -> str:
        return make_link(self.public_url or self.local_url, self.hub.key)

    def start(self) -> str:
        """Start serving and return the join link. Blocking (run it in a worker thread from async code)."""
        token = None
        if self.tunnel:
            token = self.authtoken or ngrok_token()
            if not token:
                raise RuntimeError(NO_TOKEN)

        import uvicorn

        config = uvicorn.Config(self.hub.app(), host="127.0.0.1", port=0, log_level="warning",
                                access_log=False, lifespan="off",
                                timeout_graceful_shutdown=2)  # don't wait out long-polls
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True, name="agent-link-hub")
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if time.monotonic() > deadline or not threading.main_thread().is_alive():
                raise RuntimeError("the hub didn't start")
            time.sleep(0.02)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.local_url = f"http://127.0.0.1:{port}"
        if not self.tunnel:
            return self.link

        import ngrok

        try:
            listener = _outside_loop(ngrok.forward, port, authtoken=token)
        except Exception as exc:  # the SDK raises (summary, details, ERR_NGROK_code) tuples
            self.stop()
            parts = [str(a).strip() for a in exc.args] or [str(exc)]
            detail = " ".join(parts[1:2] or parts[:1]) + (f" ({parts[2]})" if len(parts) > 2 else "")
            hint = ("\nCheck the authtoken; `agent-link set-token` or host(authtoken=...) replaces it."
                    if re.search(r"authtoken|ERR_NGROK_(105|106|107|4018)\b", str(exc), re.I) else "")
            raise RuntimeError(f"ngrok refused the tunnel: {detail}{hint}") from None
        if self.authtoken:  # it works: keep it for next time
            save_ngrok_token(self.authtoken)
        self.public_url = listener.url()
        return self.link

    def stop(self) -> None:
        if self.public_url:
            try:
                import ngrok

                _outside_loop(ngrok.disconnect, self.public_url)
            except Exception:
                pass
            self.public_url = None
        if self._server is not None:
            self._server.should_exit = True
            if self._thread is not None and self._thread is not threading.current_thread():
                self._thread.join(10)  # gone for good before we return
