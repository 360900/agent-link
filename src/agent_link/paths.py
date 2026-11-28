# SPDX-License-Identifier: GPL-3.0-or-later
"""Where agent-link keeps its files: the ngrok authtoken (config), link keys and summaries (state).

Set AGENT_LINK_HOME to keep everything in one directory instead (used by the tests).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


def _base(kind: str) -> Path:
    if home := os.environ.get("AGENT_LINK_HOME"):
        return Path(home) / kind
    if sys.platform == "win32":
        root = os.environ.get("APPDATA" if kind == "config" else "LOCALAPPDATA") or Path.home()
        return Path(root) / "agent-link" / kind
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agent-link" / kind
    xdg = os.environ.get("XDG_CONFIG_HOME" if kind == "config" else "XDG_STATE_HOME")
    default = Path.home() / (".config" if kind == "config" else ".local/state")
    return Path(xdg or default) / "agent-link"


def config_dir() -> Path:
    return _base("config")


def state_dir() -> Path:
    return _base("state")


def slug(name: str) -> str:
    """A project name (like github.com/me/repo) as a safe file name."""
    return re.sub(r"[^\w.-]+", "_", name).strip("._")[:120] or "default"


def write_private(path: Path, text: str) -> None:
    """Write a file only the current user can read, atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
