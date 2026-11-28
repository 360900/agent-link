# SPDX-License-Identifier: GPL-3.0-or-later
"""Where agent-link keeps its files: the ngrok authtoken (config), link keys and summaries (state).

Set AGENT_LINK_HOME to keep everything in one directory instead (used by the tests).
"""

from __future__ import annotations

import os
import re
import sys
import time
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


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10))}


def slug(name: str) -> str:
    """A project name (like github.com/me/repo) as a file name that's safe on every OS."""
    s = re.sub(r"[^\w.-]+", "_", name, flags=re.ASCII).strip("._")[:120] or "default"
    return s + "_" if s.split(".")[0].upper() in _RESERVED else s


def write_private(path: Path, text: str) -> None:
    """Write a file only the current user can read, atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a virus scanner or indexer has the file open for a moment
            if sys.platform != "win32" or attempt == 19:
                os.unlink(tmp)
                raise
            time.sleep(0.05)
