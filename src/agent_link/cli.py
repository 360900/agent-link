# SPDX-License-Identifier: GPL-3.0-or-later
"""The `agent-link` command: the MCP server (stdio), plus saving the ngrok authtoken."""

from __future__ import annotations

import argparse
import getpass
import os
import signal
import sys

import anyio

from . import __version__


async def _serve() -> None:
    import logging

    from .server import create_server

    for noisy in ("httpx2", "httpx", "uvicorn.error"):  # stderr is the MCP client's log; keep it useful
        logging.getLogger(noisy).setLevel(logging.WARNING)

    mcp, me = create_server()

    # MCP clients (Claude Code, opencode) usually stop servers with a signal rather than by
    # closing stdin. Leave the hub (freeing our claims) and stop hosting before going.
    def on_signal(signum: int, _frame: object) -> None:
        me.close_now()
        os._exit(128 + signum)

    for name in ("SIGTERM", "SIGHUP", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)
    try:
        await mcp.run_stdio_async()
    finally:
        with anyio.CancelScope(shield=True):
            await me.close()  # leave the hub (releasing claims) and stop hosting


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agent-link",
        description="MCP server that lets coding agents on different computers work on one repo together. "
                    "Without a command it serves MCP on stdio: claude mcp add agent-link -- agent-link")
    parser.add_argument("--version", action="version", version=f"agent-link {__version__}")
    sub = parser.add_subparsers(dest="command")
    tok = sub.add_parser("set-token", help="save the ngrok authtoken used for hosting")
    tok.add_argument("token", nargs="?", help="the token (asked for when left out, so it stays out of shell history)")
    args = parser.parse_args(argv)

    if args.command == "set-token":
        from .host import save_ngrok_token, token_file

        print("Your authtoken is at https://dashboard.ngrok.com/get-started/your-authtoken", file=sys.stderr)
        token = args.token or getpass.getpass("ngrok authtoken: ")
        try:
            save_ngrok_token(token)
        except ValueError as exc:
            sys.exit(f"agent-link: {exc}")
        print(f"Saved to {token_file()}.", file=sys.stderr)
        return
    anyio.run(_serve)


if __name__ == "__main__":
    main()
